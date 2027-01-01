import asyncio
from operator import attrgetter

from litestar.di import NamedDependency
from litestar.exceptions import (
    ClientException,
    NotFoundException,
    PermissionDeniedException,
)

from common import experimental_features_enabled

from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated, Any, Literal

from data.access_levels.actions import AuthAction
from data.input_output import DataSourceManager
from data.journal import JournalAction, not_journaled
from data.pairings.bbp_history import TeamTournamentHistory
from data.pairings.engines import BbpPairings, ScheduledRoundRobin, TeamSwissEngine
from data.pairings.round_robin_editor import RoundRobinScheduleEditor
from data.pairings.bbp_history import TournamentHistoryPlayer
from litestar import delete, get, patch, put, post
from litestar.plugins.htmx import ClientRefresh, HTMXRequest
from litestar.enums import MediaType, RequestEncodingType
from litestar.params import Body, FromPath, FromQuery
from litestar.response import Response, Template
from litestar.status_codes import HTTP_200_OK
from litestar_htmx import HTMXTemplate
from litestar.channels import ChannelsPlugin
from web.channels import event_channel, mark_tournament_change_announced

from common.exception import SharlyChessException
from common.i18n import _, ngettext
from common.logger import get_logger
from data.board import Board
from data.player import TournamentPlayer
from data.snapshot import SnapshotReason
from data.snapshot_worker import SnapshotScheduler
from data.event import Event
from data.teams.extra_game import (
    EXTRA_GAME_RESULTS,
    ExtraGame,
    parse_extra_game_row_id,
)
from data.teams.team import Team
from data.teams.team_board import TeamBoard
from data.print_documents.documents import (
    AccelerationRulesPrintDocument,
    PairingPrintDocument,
    PlayerRankingPrintDocument,
)
from data.print_documents.options import TournamentPrintOption
from data.loader import EventLoader
from data.permissions import (
    PairingAction,
    RoundStatus,
    WarningLevel,
    starts_manual_pairing,
)
from data.pairings.manual_pairing import (
    both_against_preference,
    bye_eligibility_violations,
    bye_violations,
    changed_pairs,
    colour_violations,
    describe_pairs,
    differing_pairs,
    moved_member_seats,
    pair_labels,
    pairing_violations,
    round_pairs,
    seat_rows,
    team_pairing_violations,
)
from data.pibes import (
    RATING_CORRECTION_RESULTS,
    Pibe,
    PibeType,
    adjournment_description,
    describe_round_changes,
    round_snapshot,
)
from data.tournament import Tournament
from database.sqlite.event.event_database import EventDatabase
from utils.enum import (
    CheckInStatus,
    Result,
    ScoreType,
    ProhibitedPairingConstraint,
    TeamByeType,
)
from plugins.manager import plugin_manager
from web.controllers.admin.base_event_admin_controller import (
    BaseEventAdminWebContext,
    BaseEventAdminController,
)
from web.controllers.admin.event_documents_controller import export_toolbar_context
from web.controllers.admin.player_admin_controller import PlayerAdminController
from web.controllers.base_controller import WebContext
from web.guards import (
    EventGuard,
    TournamentActionGuard,
    SetExtraGameResultGuard,
    SetResultGuard,
)
from web.messages import Message
from web.session import (
    SessionPairingsShowWithoutResults,
    SessionPairingsUnlockedWarningLevel,
    PairingsPageIdentifier,
    SessionPairingsPageIdentifier,
    SessionPairingsSelectedTournament,
    SessionPairingsSelectedRound,
    SessionPairingsBoardSort,
    SessionPairingsPairAndPublish,
    SessionPairingsAllUnselectedTournaments,
    SessionSchedulePlayedGamesUnlocked,
)
from web.utils import SelectOption

logger = get_logger()

_pairing_locks: dict[tuple[str, int], asyncio.Lock] = defaultdict(asyncio.Lock)


@asynccontextmanager
async def pairing_engine_run(tournament: Tournament) -> AsyncIterator[Tournament]:
    """Serialises the pairing runs of a tournament and yields the tournament
    as stored once the previous run is over, for the engine to work on.

    The engine runs in a thread so that the server keeps answering the other
    clients meanwhile; a second submission waiting here must then see the
    pairings of the first one, not the tournament it loaded before them."""
    async with _pairing_locks[(tournament.event.uniq_id, tournament.id)]:
        event = EventLoader().load_event(tournament.event.uniq_id)
        yield event.tournaments_by_id[tournament.id]


# Bonus / penalty points are exported in the TRF26 299 record, whose
# point fields are ``[-]11.5``: four columns holding either a sign or a
# second integer digit, never both. Rounded inwards to a multiple of the
# form's 0.5 step, which is anchored on the minimum — an unaligned bound
# would make ordinary values like -1 unenterable.
MIN_POINT_ADJUSTMENT = -9.5
MAX_POINT_ADJUSTMENT = 99.5

# Sent by the entries of the Pair menu, whose choice the session keeps for the
# requests that follow (the modals shown before the pairing, the pairing).
PAIR_AND_PUBLISH_HEADER = 'X-Sharly-Pair-And-Publish'


class PairingsAdminWebContext(BaseEventAdminWebContext):
    def __init__(
        self,
        request: HTMXRequest,
        tournament_id: int | None = None,
        round_: int | None = None,
        board_id: int | None = None,
        player_id: int | None = None,
        action: PairingAction | None = None,
        load_check_in_data: bool = False,
        reload_event: bool = False,
    ):
        super().__init__(request, reload_event)
        self.admin_tournament: Tournament | None = None
        self.allowed_tournaments = self.client.allowed_tournaments_for_action(
            AuthAction.VIEW_PAIRINGS_TAB
        )
        event = self.get_admin_event()
        if tournament_id:
            if tournament_id not in event.tournaments_by_id:
                raise NotFoundException(
                    f'Unknown tournament ID [{tournament_id}] '
                    f'for event [{event.uniq_id}]'
                )
            self.admin_tournament = event.tournaments_by_id[tournament_id]
        elif self.allowed_tournaments:
            session_tournament_id = SessionPairingsSelectedTournament(
                self.request, event
            ).get()
            if session_tournament_id in [
                tournament.id for tournament in self.allowed_tournaments
            ]:
                self.admin_tournament = event.tournaments_by_id[session_tournament_id]
            else:
                self.admin_tournament = self.allowed_tournaments[0]
        if load_check_in_data:
            plugin_manager.hook_for_event(event, 'load_tournament_check_in_data')(
                tournament=self.get_admin_tournament()
            )

        self.display_rankings = self.admin_tournament and (
            self.admin_tournament.finished
            and (round_ is None or round_ > self.admin_tournament.rounds)
        )

        if self.admin_tournament is None:
            self.admin_round = 0
        elif round_:
            self.admin_round = round_
        elif session_round := SessionPairingsSelectedRound(
            self.request, self.admin_tournament
        ).round_to_show():
            max_round = (
                self.admin_tournament.current_round or 1
            ) + self.admin_tournament.finished
            self.admin_round = min(session_round, max_round)
        else:
            self.admin_round = self.admin_tournament.current_round or 1

        if self.admin_tournament and (
            self.admin_round > self.admin_tournament.rounds or self.display_rankings
        ):
            self.admin_round = self.admin_tournament.rounds

        self.round_status = RoundStatus.from_round(
            self.admin_round,
            self.admin_tournament.current_round if self.admin_tournament else 0,
        )

        self.admin_boards: list[Board] = []
        self.admin_boards_sortable = False
        self.admin_board_sort = SessionPairingsBoardSort(request).get()
        pair_and_publish = SessionPairingsPairAndPublish(request, event)
        if (choice := request.headers.get(PAIR_AND_PUBLISH_HEADER)) is not None:
            pair_and_publish.set(choice == '1')
        self.pair_and_publish = pair_and_publish.get()
        # Set after a board-only points update and cleared by full-page rendering.
        self.scoped_recompute = False
        if self.admin_tournament is not None:
            if self.display_rankings:
                self.admin_tournament.compute_tournament_player_ranks()
            else:
                only_players = self._points_recompute_scope(event, board_id, action)
                self.scoped_recompute = only_players is not None
                self.admin_tournament.set_for_round(
                    self.admin_round, only_players=only_players
                )
                self.admin_boards = self.admin_tournament.get_round_boards(
                    self.admin_round
                )
                self.admin_boards_sortable = (
                    not event.is_team_event
                    and not self.admin_tournament.leave_fixed_board_holes
                    and any(
                        player.fixed
                        for player in self.admin_tournament.tournament_players
                    )
                )
                if self.admin_boards_sortable and self.admin_board_sort != 'natural':
                    self.admin_boards = sorted(
                        self.admin_boards, key=lambda board: board.number
                    )

        if SessionPairingsShowWithoutResults(request).get():
            self.admin_filtered_boards = [
                b
                for b in self.admin_boards
                if b.result in (Result.NO_RESULT, Result.ADJOURNED)
                or self._awaits_board_winner(b)
            ]
        else:
            self.admin_filtered_boards = self.admin_boards

        self.admin_unpaired: list[TournamentPlayer] = []
        self.admin_unpaired_holes: list[dict[str, Any]] = []
        self.admin_bye_players: list[TournamentPlayer] = []
        self.admin_absent_players: list[TournamentPlayer] = []
        self.admin_team_bye: list[Team] = []
        self.admin_team_unpaired: list[Team] = []
        self.admin_team_absent: list[Team] = []
        self.admin_waiting_groups: list[dict[str, Any]] = []
        if not self.display_rankings:
            self.reload_unpaired_player_lists()
            self.reload_unpaired_team_lists()
            self.reload_waiting_lists()

        self.admin_board: Board | None = None
        if board_id is not None:
            self.admin_board = next(
                (b for b in self.admin_boards if b.id == board_id), None
            )

        self.admin_player: TournamentPlayer | None = None
        if player_id is not None:
            assert self.admin_tournament is not None
            self.admin_player = next(
                (
                    p
                    for p in self.admin_tournament.tournament_players
                    if p.id == player_id
                ),
                None,
            )

        self.unlocked_level = WarningLevel.NONE
        if not tournament_id:
            # Reset the unlocked warning level if coming from another page
            SessionPairingsPageIdentifier(request).unset()
        else:
            page_identifier = PairingsPageIdentifier(
                event.uniq_id, tournament_id, self.admin_round
            )

            session_page_identifier = SessionPairingsPageIdentifier(request).get()
            if page_identifier != session_page_identifier:
                SessionPairingsPageIdentifier(request).set(page_identifier)
                SessionPairingsUnlockedWarningLevel(request).set(WarningLevel.NONE)
            else:
                self.unlocked_level = SessionPairingsUnlockedWarningLevel(request).get()
        if (
            self.admin_tournament is not None
            and self.admin_round
            and self.admin_tournament.manual_pairing_round == self.admin_round
        ):
            self.unlocked_level = max(self.unlocked_level, WarningLevel.CONFIRMATION)
        self.requires_refresh = False
        self.correction_snapshot: dict[str, str] | None = None
        if action and not self.updates_adjourned_game(action):
            self._pass_warning(action)

    async def snapshot_before_breach(self, reason: SnapshotReason) -> None:
        """Backs the event up before a change to a round the rounds that
        followed were paired from.

        The change is logged as a pairing integrity breaching event, and the
        arbiter has to be able to put the tournament back exactly as it was
        without having thought of it beforehand. *reason* names the change
        they are about to make, which is what they recognise the backup by.
        """
        if self.correction_snapshot is None or self.admin_tournament is None:
            return
        await SnapshotScheduler.snapshot_before_async(
            self.admin_tournament.event.uniq_id,
            reason,
            self.admin_round,
            self.admin_tournament.id,
        )

    def updates_adjourned_game(self, action: PairingAction) -> bool:
        """Whether *action* enters the result of an adjourned game, which is
        allowed at any time without warning."""
        return (
            action == PairingAction.RESULT_UPDATE
            and self.admin_board is not None
            and self.admin_board.result.is_adjourned
        )

    @property
    def corrects_for_rating(self) -> bool:
        """Whether the games of the round are corrected for the rating
        report only, the rounds paired from it having been played
        (C.04.2:4.3)."""
        return (
            self.admin_tournament is not None
            and self.admin_tournament.pairing_system.supports_fide_mode
            and self.round_status == RoundStatus.PAST
        )

    def _pass_warning(self, action: PairingAction) -> None:
        """Run the checks of the warning *action* raises, the user having
        confirmed it: leave FIDE mode for a prohibited action, unlock the
        round for the next actions of the same level, or get ready to log a
        correction."""
        tournament = self.get_admin_tournament()
        permission_handler = tournament.pairing_system.permission_handler
        if action not in permission_handler.existing_actions(self.round_status):
            raise ClientException(
                f'Action [{action}] does not exist for '
                f'round with status [{self.round_status}].'
            )
        manual_pairing_round = tournament.manual_pairing_round
        if manual_pairing_round is not None and action == PairingAction.FULL_PAIRING:
            raise ClientException(
                f'Action [{action}] waits for the pairings of round '
                f'[{manual_pairing_round}] to be validated.'
            )
        required_level = permission_handler.required_level(self.round_status, action)
        if required_level == WarningLevel.FIDE_PROHIBITED and tournament.fide_mode:
            if not self.request.query_params.get('leave_fide_mode'):
                raise ClientException(
                    f'Action [{action}] is prohibited in FIDE mode '
                    f'for round with status [{self.round_status}].'
                )
            tournament.leave_fide_mode()
            Message.warning(
                self.request,
                _('Tournament [{tournament}] has left FIDE mode.').format(
                    tournament=tournament.name
                ),
            )
        level = required_level.effective(tournament.fide_mode)
        if not level.asks_user:
            return
        if starts_manual_pairing(action, self.round_status, tournament.fide_mode):
            if manual_pairing_round is None:
                tournament.start_manual_pairing(self.admin_round)
                self.requires_refresh = True
            elif manual_pairing_round != self.admin_round:
                raise ClientException(
                    f'The pairings of round [{manual_pairing_round}] are being '
                    f'edited, not those of round [{self.admin_round}].'
                )
            self.unlocked_level = WarningLevel.CONFIRMATION
            return
        if tournament.logs_pairing_breaches and self.round_status in (
            RoundStatus.PREVIOUS,
            RoundStatus.PAST,
        ):
            self.correction_snapshot = round_snapshot(tournament, self.admin_round)
        if (
            level > self.unlocked_level
            and permission_handler.confirmation_unlocks_round(
                self.round_status, tournament.fide_mode
            )
        ):
            SessionPairingsUnlockedWarningLevel(self.request).set(level)
            self.unlocked_level = level
            self.requires_refresh = True

    @property
    def has_unpaired(self) -> bool:
        """Whether the page shows the column of the players or teams to pair,
        the absents and the byes."""
        tournament = self.admin_tournament
        if (
            tournament is None
            or self.display_rankings
            or (self.schedule_editor is not None and self.schedule_editor.editing)
        ):
            return False
        if self.get_admin_event().is_team_event:
            if not tournament.pairing_system.paired_by_team:
                # The team column stays once the round is paired, so that
                # line-ups can still be changed.
                return len(tournament.teams) > 0
            # A knock-out names who is still in, by bracket. Before a round
            # is paired, the column lets line-ups be set; once paired, they
            # are edited from the match headers.
            if tournament.pairing_system.eliminates_participants:
                return len(self.admin_waiting_groups) > 0
            if not tournament.round_has_pairings(self.admin_round) and tournament.teams:
                return True
            return bool(
                self.admin_team_bye
                or self.admin_team_unpaired
                or self.admin_team_absent
            )
        return bool(
            self.admin_unpaired
            or self.admin_bye_players
            or self.admin_absent_players
            or self.admin_waiting_groups
        )

    @property
    def _manual_pairing_pending_message(self) -> str | None:
        if (
            self.admin_tournament is None
            or (round_ := self.admin_tournament.manual_pairing_round) is None
        ):
            return None
        return _('Validate the pairings of round {round} first.').format(round=round_)

    def log_correction(self) -> None:
        """Log the change the confirmed action made to a round the current
        one was paired from."""
        if self.correction_snapshot is None:
            return
        before, self.correction_snapshot = self.correction_snapshot, None
        tournament = self.get_admin_tournament()
        event = EventLoader.get(self.request).load_event(tournament.event.uniq_id)
        description = describe_round_changes(
            before,
            round_snapshot(event.tournaments_by_id[tournament.id], self.admin_round),
        )
        if not description:
            return
        pibe = Pibe(PibeType.CORRECTION, self.admin_round, description)
        tournament.log_pibe(pibe)
        Message.info(
            self.request,
            _('Correction logged: {correction}').format(
                correction=pibe.summary(tournament)
            ),
        )

    def log_adjournment(self, board_id: int) -> None:
        """Log the result entered for the adjourned game of *board_id* after
        the next round was paired."""
        tournament = self.get_admin_tournament()
        event = EventLoader.get(self.request).load_event(tournament.event.uniq_id)
        reloaded_tournament = event.tournaments_by_id[tournament.id]
        board = reloaded_tournament.boards_by_id[board_id]
        pibe = Pibe(
            PibeType.ADJOURNMENT,
            board.round,
            adjournment_description(reloaded_tournament, board),
        )
        tournament.log_pibe(pibe)
        Message.info(
            self.request,
            _('Adjourned game logged: {adjournment}').format(
                adjournment=pibe.trf_comment
            ),
        )

    def _awaits_board_winner(self, board: Board) -> bool:
        """Whether a drawn knock-out game is still waiting for its winner to
        be designated."""
        assert self.admin_tournament is not None
        advancement = self.admin_tournament.knockout.board_advancement(board)
        return advancement is not None and advancement.winner_id is None

    def _awaits_team_match_winner(self, team_board: TeamBoard) -> bool:
        """Whether a tied knock-out match is still waiting for its winner to
        be designated."""
        assert self.admin_tournament is not None
        advancement = self.admin_tournament.knockout.team_board_advancement(team_board)
        return advancement is not None and advancement.winner_id is None

    def _points_recompute_scope(
        self,
        event: Event,
        board_id: int | None,
        action: PairingAction | None,
    ) -> list[TournamentPlayer] | None:
        """Return the affected board's players, or ``None`` for the full field."""
        if action != PairingAction.RESULT_UPDATE or board_id is None:
            return None
        if event.is_team_event or self.display_rankings:
            return None
        assert self.admin_tournament is not None
        board = next(
            (
                b
                for b in self.admin_tournament.get_round_boards(self.admin_round)
                if b.id == board_id
            ),
            None,
        )
        if board is None:
            return None
        players = [
            player
            for player in (
                board.optional_white_tournament_player,
                board.black_tournament_player,
            )
            if player is not None
        ]
        return players or None

    def reload_unpaired_player_lists(self) -> None:
        self.admin_absent_players = []
        self.admin_bye_players = []
        self.admin_unpaired = []
        if not self.admin_tournament:
            return
        # Team-vs-team systems pair teams, not individual players; the unpaired
        # / bye / absent player sidebar isn't meaningful in that mode.
        if (
            self.admin_tournament.event.is_team_event
            and self.admin_tournament.pairing_system.paired_by_team
        ):
            return
        unpaired = self.admin_tournament.get_unpaired_tournament_players(
            self.admin_boards, self.admin_round
        )
        if self.admin_tournament.event.is_team_event:
            # Flat team systems (Molter) reach here — team-vs-team systems
            # already returned above. Only players seated in a team's lineup
            # for this round belong in the "to pair" list; benched players
            # aren't meant to play. Reads the lineup, never writes it.
            round_ = self.admin_round or 1
            seated_ids: set[int] = set()
            for team in self.admin_tournament.teams:
                for player in team.effective_round_slots(round_):
                    if player is not None:
                        seated_ids.add(player.id)
            unpaired = [player for player in unpaired if player.id in seated_ids]
            self.admin_unpaired_holes = self._unpaired_holes(round_)
        if self.admin_tournament.pairing_system.split_unpaired_and_bye_players:
            for player in sorted(unpaired, key=attrgetter('name_sort_key')):
                check_in_status = player.check_in_status_for_round(self.admin_round)
                if check_in_status == CheckInStatus.ABSENT:
                    self.admin_absent_players.append(player)
                elif check_in_status == CheckInStatus.PRESENT:
                    self.admin_unpaired.append(player)
                else:
                    self.admin_bye_players.append(player)
        else:
            self.admin_unpaired = sorted(unpaired, key=attrgetter('name_sort_key'))

    def reload_waiting_lists(self) -> None:
        """The side column of a knock-out about to be drawn: who is still in,
        by bracket, and who is out. Empty for every other system, and for a
        round already drawn."""
        self.admin_waiting_groups = []
        tournament = self.admin_tournament
        if tournament is None or self.display_rankings:
            return
        sections = tournament.knockout.side_sections(
            self.admin_round, tournament.is_team_tournament
        )
        if not sections:
            return
        by_id: dict[int, Any] = (
            tournament.event.teams_by_id
            if tournament.pairing_system.paired_by_team
            else tournament.tournament_players_by_id
        )
        for section in sections:
            members = [by_id[id_] for id_ in section['ids'] if id_ in by_id]
            if members:
                self.admin_waiting_groups.append(
                    {
                        'label': section['label'],
                        'members': members,
                        'collapsed': section['collapsed'],
                    }
                )

    def _unpaired_holes(self, round_: int) -> list[dict[str, Any]]:
        """The round's unboarded table cells as ``{'index', 'label'}`` for the
        sidebar — a waiting player can be given a forfeit win on one. Thin
        wrapper over :meth:`Tournament.unboarded_holes`."""
        if self.admin_tournament is None:
            return []
        return [
            {'index': index, 'label': label}
            for index, label in self.admin_tournament.board_operations.unboarded_holes(
                round_
            )
        ]

    def reload_unpaired_team_lists(self) -> None:
        """Populate the team-side equivalents of the player byes /
        unpaired lists.

        Manual byes (HPB / FPB / ZPB) sit in ``admin_team_bye`` and
        are rendered in the side column only — they're hidden from
        the main team-blocks table. Teams without any envelope for
        the round are *to-pair* and land in ``admin_team_unpaired``.
        PAB envelopes are engine-assigned and stay on the main table
        as bye blocks; they don't appear in either list."""
        self.admin_team_bye = []
        self.admin_team_unpaired = []
        self.admin_team_absent = []
        if not self.admin_tournament:
            return
        if not (
            self.admin_tournament.event.is_team_event
            and self.admin_tournament.pairing_system.paired_by_team
        ):
            return
        if not self.admin_tournament.pairing_system.show_unpaired_team_modal:
            # Fixed-schedule team systems (round-robin, two-game match) pair
            # every team from the schedule, present or not — there's no
            # absent / unpaired team to manage, so leave the lists empty and
            # let the Pair button generate directly (no absent-team prompt).
            return
        teams = [
            team
            for team in self.admin_tournament.event.sorted_teams
            if team.tournament_id == self.admin_tournament.id
        ]
        on_board_team_ids: set[int] = set()
        manual_bye_team_ids: set[int] = set()
        for team_board in self.admin_tournament.get_round_team_boards(self.admin_round):
            stb = team_board.stored_team_board
            if stb.team_b_id is None and stb.bye_type in TeamByeType.manual_bye_types():
                manual_bye_team_ids.add(stb.team_a_id)
                continue
            on_board_team_ids.add(stb.team_a_id)
            if stb.team_b_id is not None:
                on_board_team_ids.add(stb.team_b_id)
        teams_by_id = {team.id: team for team in teams}
        for team_id in manual_bye_team_ids:
            team = teams_by_id.get(team_id)
            if team is not None:
                self.admin_team_bye.append(team)
        for team in teams:
            if team.id in on_board_team_ids or team.id in manual_bye_team_ids:
                continue
            if team.check_in:
                self.admin_team_unpaired.append(team)
            else:
                self.admin_team_absent.append(team)

    @property
    def template_context(self) -> dict[str, Any]:
        allowed_actions = []
        existing_actions = []
        confirmation_unlocks_round = True

        default_print_document = PairingPrintDocument.static_id()

        if self.admin_tournament:
            permission_handler = self.admin_tournament.pairing_system.permission_handler
            allowed_actions = permission_handler.allowed_actions(
                self.round_status, self.unlocked_level, self.admin_tournament.fide_mode
            )
            existing_actions = permission_handler.existing_actions(self.round_status)
            if self.updates_adjourned_game(PairingAction.RESULT_UPDATE):
                allowed_actions.append(PairingAction.RESULT_UPDATE)
            confirmation_unlocks_round = permission_handler.confirmation_unlocks_round(
                self.round_status, self.admin_tournament.fide_mode
            )

            if (
                self.display_rankings
                or self.admin_round < self.admin_tournament.current_round
                or self.admin_tournament.is_round_finished(self.admin_round)
            ):
                default_print_document = PlayerRankingPrintDocument.static_id()

        schedule_editor = self.schedule_editor
        schedule_editing = schedule_editor is not None and schedule_editor.editing
        schedule_violations = (
            schedule_editor.violations()
            if schedule_editor is not None and schedule_editing
            else []
        )

        tournament_ids = [tournament.id for tournament in self.allowed_tournaments]
        current_index = (
            tournament_ids.index(self.admin_tournament.id)
            if self.admin_tournament
            else 0
        )
        prev_tournament_id = (
            tournament_ids[current_index - 1] if current_index > 0 else None
        )
        next_tournament_id = (
            tournament_ids[current_index + 1]
            if current_index < len(tournament_ids) - 1
            else None
        )

        return super().template_context | {
            'admin_event_tab': 'admin-event-pairings-tab',
            'admin_tournament': self.admin_tournament,
            'admin_tournament_id': self.value_to_form_data(self.admin_tournament.id)
            if self.admin_tournament
            else None,
            'prev_tournament_id': prev_tournament_id,
            'next_tournament_id': next_tournament_id,
            'admin_round': self.admin_round,
            'admin_boards': self.admin_boards,
            'admin_boards_sortable': self.admin_boards_sortable,
            'admin_board_sort': self.admin_board_sort,
            'pair_and_publish': self.pair_and_publish,
            'pair_and_publish_header': PAIR_AND_PUBLISH_HEADER,
            'round_status': self.round_status,
            'corrects_for_rating': self.corrects_for_rating,
            'display_rankings': self.display_rankings,
            'unsafe_editing': self.unlocked_level.asks_user,
            'confirmation_unlocks_round': confirmation_unlocks_round,
            'allowed_actions': allowed_actions,
            'existing_actions': existing_actions,
            'tournament_options': self.get_tournament_options(self.allowed_tournaments),
            'admin_filtered_boards': self.admin_filtered_boards,
            'admin_team_boards': (
                [
                    tb
                    for tb in self.admin_tournament.get_round_team_boards(
                        self.admin_round
                    )
                    if not (
                        tb.stored_team_board.team_b_id is None
                        and tb.stored_team_board.bye_type
                        in TeamByeType.manual_bye_types()
                    )
                    # 'In play' hides the matches whose boards all have a
                    # result (the whole match, to keep board context), unless
                    # the match is tied and its winner is yet to be designated.
                    and not (
                        SessionPairingsShowWithoutResults(self.request).get()
                        and tb.boards
                        and all(
                            board.result not in (Result.NO_RESULT, Result.ADJOURNED)
                            for board in tb.boards
                        )
                        and not self._awaits_team_match_winner(tb)
                    )
                ]
                if self.admin_tournament and not self.display_rankings
                else []
            ),
            'admin_unpaired': self.admin_unpaired,
            'has_unpaired': self.has_unpaired,
            'admin_waiting_groups': self.admin_waiting_groups,
            'admin_unpaired_holes': self.admin_unpaired_holes,
            'admin_bye_players': self.admin_bye_players,
            'admin_absent_players': self.admin_absent_players,
            'admin_team_bye': self.admin_team_bye,
            'admin_team_unpaired': self.admin_team_unpaired,
            'admin_team_absent': self.admin_team_absent,
            'pairings_generation_disabled_message': self.admin_tournament
            and not self.display_rankings
            and self.admin_tournament.pairings_generation_disabled_message(
                self.admin_round
            ),
            'manual_pairing_pending_message': self._manual_pairing_pending_message,
            'show_without_results': SessionPairingsShowWithoutResults(
                self.request
            ).get(),
            'board': self.admin_board,
            'wtp': self.admin_board.optional_white_tournament_player
            if self.admin_board
            else None,
            'btp': self.admin_board.black_tournament_player
            if self.admin_board
            else None,
            'experimental_features_enabled': experimental_features_enabled(),
            'default_print_document': default_print_document,
            'schedule_editor': schedule_editor,
            'schedule_editing': schedule_editing,
            'schedule_violations': schedule_violations,
            'schedule_can_force': (
                schedule_editor is not None
                and schedule_editor.can_force(schedule_violations)
            ),
        }

    @property
    def schedule_editor(self) -> RoundRobinScheduleEditor | None:
        """The editor of the schedule of a round-robin, not shown with the
        final rankings."""
        tournament = self.admin_tournament
        if (
            tournament is None
            or self.display_rankings
            or not isinstance(tournament.pairing_variation.engine, ScheduledRoundRobin)
        ):
            return None
        return RoundRobinScheduleEditor(
            tournament,
            played_games_unlocked=SessionSchedulePlayedGamesUnlocked(
                self.request, tournament
            ).get(),
        )

    def get_admin_tournament(self) -> Tournament:
        assert self.admin_tournament is not None
        return self.admin_tournament

    def get_admin_board(self) -> Board:
        assert self.admin_board is not None
        return self.admin_board

    def get_admin_player(self) -> TournamentPlayer:
        assert self.admin_player is not None
        return self.admin_player


@dataclass
class PairingsLiveUpdate:
    """What a page tells of its pairings when it asks for a live update: the
    boards it shows, the boards and the players whose results or check-ins
    changed (None when not known), whether check-ins are among the changes,
    and whether it shows the column of the players to pair."""

    shown_board_ids: list[int]
    changed_board_ids: list[int] | None
    changed_player_ids: list[int] | None
    check_ins_changed: bool
    has_unpaired: bool


class AllTournamentsAction(StrEnum):
    PAIR = 'pair'
    PUBLISH = 'publish'


@dataclass
class AllTournamentsRow:
    """A tournament of the modal pairing or publishing the tournaments of an
    event at once: the round it would pair or publish with *action*, or the
    *reason* it can do neither, the absent players to set aside before
    pairing, and whether it is ticked."""

    tournament: Tournament
    round: int
    action: AllTournamentsAction | None = None
    reason: str | None = None
    absent_players: list[TournamentPlayer] = field(default_factory=list)
    selected: bool = False

    @property
    def over_half_absent(self) -> bool:
        return len(self.absent_players) > self.tournament.player_count / 2


class PairingsAdminController(BaseEventAdminController):
    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [  # noqa: RUF012
        EventGuard(),
        TournamentActionGuard(AuthAction.VIEW_PAIRINGS_TAB),
    ]

    @classmethod
    def _admin_event_pairings_render(
        cls,
        web_context: PairingsAdminWebContext,
        template_context: dict[str, Any] | None = None,
    ) -> Template:
        web_context.log_correction()
        # Replace any board-only calculation before rendering the full table.
        if web_context.scoped_recompute and web_context.admin_tournament is not None:
            web_context.admin_tournament.set_for_round(web_context.admin_round)
            web_context.scoped_recompute = False
        return cls._admin_base_event_render(
            web_context.template_context | (template_context or {}),
        )

    @get(
        path=[
            '/event/{event_uniq_id:str}/pairings',
            '/event/{event_uniq_id:str}/pairings/{tournament_id:int}',
            '/event/{event_uniq_id:str}/pairings/{tournament_id:int}/{round:int}',
        ],
        name='admin-event-pairings-tab',
    )
    async def htmx_admin_pairings_tab(
        self,
        request: HTMXRequest,
        tournament_id: FromQuery[int | None],
        round: FromQuery[int | None],
        show_without_results: FromQuery[bool | None] = None,
        board_sort: FromQuery[str | None] = None,
        skip_ratings_warning: FromQuery[bool] = False,
    ) -> Template:
        if show_without_results is not None:
            SessionPairingsShowWithoutResults(request).set(show_without_results)
        if board_sort in ('board', 'natural'):
            SessionPairingsBoardSort(request).set(board_sort)
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        event = web_context.get_admin_event()
        if tournament := web_context.admin_tournament:
            SessionPairingsSelectedTournament(request, event).set(tournament.id)
            if admin_round := web_context.admin_round:
                SessionPairingsSelectedRound(request, tournament).set_shown(admin_round)

        return self._admin_event_pairings_render(
            web_context, {'skip_ratings_warning': skip_ratings_warning}
        )

    @post(
        path='/event/{event_uniq_id:str}/pairings/live-update/{tournament_id:int}/{round:int}',
        name='admin-event-pairings-live-update',
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_pairings_live_update(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        data: Annotated[PairingsLiveUpdate, Body()],
    ) -> Template:
        """What check-ins or results that came in bring to the pairings of a
        round on a page: the rows of the boards that changed and the parts of
        the page around them, the boards to take away, or the page to load
        again when the change cannot be put in place (a board or a match to
        add, the column of the players to pair coming or going, the rankings
        shown, or the change not being known)."""
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.admin_tournament
        if (
            tournament is None
            or web_context.display_rankings
            or data.changed_board_ids is None
            or data.changed_player_ids is None
            or web_context.has_unpaired != data.has_unpaired
        ):
            return self._pairings_live_update_reload()
        context = web_context.template_context
        team_paired = (
            web_context.get_admin_event().is_team_event
            and tournament.pairing_system.paired_by_team
        )
        if team_paired:
            filtered_ids = {
                board.id
                for team_board in context['admin_team_boards']
                for board in team_board.boards
            }
        else:
            filtered_ids = {board.id for board in web_context.admin_filtered_boards}
        shown = set(data.shown_board_ids)
        boards_by_id = {board.id: board for board in tournament.get_round_boards(round)}
        changed = [
            boards_by_id[board_id]
            for board_id in data.changed_board_ids
            if board_id in boards_by_id
        ]
        if any(board.id in filtered_ids and board.id not in shown for board in changed):
            return self._pairings_live_update_reload()
        removed = [
            board.id
            for board in changed
            if board.id in shown and board.id not in filtered_ids
        ]
        # A match is shown or hidden as a whole, and a table emptied of its
        # boards says why: both are left to a reload.
        if removed and (team_paired or shown <= set(removed)):
            return self._pairings_live_update_reload()
        return HTMXTemplate(
            template_name='/admin/pairings/live_update.html',
            context=context
            | {
                'live_action': 'patch',
                'live_boards': [board for board in changed if board.id in filtered_ids],
                'removed_board_ids': removed,
                'check_ins_changed': data.check_ins_changed,
            },
        )

    @staticmethod
    def _pairings_live_update_reload() -> Template:
        return HTMXTemplate(
            template_name='/admin/pairings/live_update.html',
            context={'live_action': 'reload'},
        )

    @get(
        path='/event/{event_uniq_id:str}/pairing/{tournament_id:int}/{round:int}/{board_id:int}',
        name='admin-event-pairing-modal',
    )
    async def htmx_admin_pairings_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        board_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round, board_id)
        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'pairing',
                'board': web_context.admin_board,
                'unlock_results': request.query_params.get('unlock') == '1',
            },
        )

    @get(
        path='/event/{event_uniq_id:str}/team-pairing/{tournament_id:int}/{round:int}/{team_board_id:int}',
        name='admin-event-team-pairing-modal',
    )
    async def htmx_admin_team_pairings_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_board_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        team_board = tournament.team_boards_by_id.get(team_board_id)
        if team_board is None:
            raise NotFoundException(f'Team board {team_board_id} not found.')
        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'team-pairing',
                'team_board': team_board,
            },
        )

    @staticmethod
    def _team_point_adjustment_context(
        tournament: Tournament, team: Team | None, round_: int
    ) -> dict[str, Any] | None:
        """Bonus/penalty data for one side of the match dialog: the
        team's current manual MP/GP/reason plus any rule-set-imposed
        adjustment and its explanation."""
        if team is None:
            return None
        manual_mp, manual_gp, reason = 0.0, 0.0, ''
        for adjustment in tournament.stored_tournament.stored_team_point_adjustments:
            if adjustment.team_id == team.id and adjustment.round_ == round_:
                manual_mp = adjustment.mp_delta
                manual_gp = adjustment.gp_delta
                reason = adjustment.reason or ''
                break
        rule_set_adjustment = tournament.point_adjustments.from_rule_set(
            team.id, round_
        )
        return {
            'team': team,
            'mp': manual_mp,
            'gp': manual_gp,
            'reason': reason,
            'rule_set_mp': rule_set_adjustment.mp if rule_set_adjustment else 0.0,
            'rule_set_gp': rule_set_adjustment.gp if rule_set_adjustment else 0.0,
            'rule_set_explanation': (
                rule_set_adjustment.explanation if rule_set_adjustment else ''
            ),
        }

    @staticmethod
    def _player_point_adjustment_context(
        tournament: Tournament, player: TournamentPlayer, round_: int
    ) -> dict[str, Any]:
        """The player's current manual delta and reason for the round.
        Individual tournaments have no match points and no rule-set
        contribution, so this is simpler than the team counterpart."""
        adjustment = tournament.point_adjustments.stored_for_player(player.id, round_)
        return {
            'player': player,
            'delta': adjustment.delta if adjustment else 0.0,
            'reason': (adjustment.reason if adjustment else '') or '',
        }

    @get(
        path='/player-point-adjustment/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}/{player_id:int}',
        name='admin-player-point-adjustment-modal',
    )
    async def htmx_admin_player_point_adjustment_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        player_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        if tournament.is_team_tournament:
            raise NotFoundException('Team events adjust whole teams, not players.')
        player = tournament.tournament_players_by_id.get(player_id)
        if player is None:
            raise NotFoundException(f'Player {player_id} not found.')
        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'player-point-adjustment',
                'pa_round': round,
                'pa_adjustment': self._player_point_adjustment_context(
                    tournament, player, round
                ),
            },
        )

    @patch(
        path='/player-point-adjustment/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}/{player_id:int}',
        name='admin-player-point-adjustment-set',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
        data=Body(media_type=RequestEncodingType.URL_ENCODED),
    )
    async def htmx_admin_player_point_adjustment_set(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        player_id: FromPath[int],
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        if tournament.is_team_tournament:
            raise NotFoundException('Team events adjust whole teams, not players.')
        player = tournament.tournament_players_by_id.get(player_id)
        if player is None:
            raise NotFoundException(f'Player {player_id} not found.')
        event = web_context.get_admin_event()
        delta = WebContext.form_data_to_float(data, 'delta') or 0.0
        # Same TRF26 299 field limit as the team adjustments.
        if not MIN_POINT_ADJUSTMENT <= delta <= MAX_POINT_ADJUSTMENT:
            Message.error(
                request,
                _('Bonus / penalty points must be between {min} and {max}.').format(
                    min=f'{MIN_POINT_ADJUSTMENT:g}', max=f'{MAX_POINT_ADJUSTMENT:g}'
                ),
            )
            return self._admin_event_pairings_render(
                PairingsAdminWebContext(request, tournament_id, round)
            )
        reason = WebContext.form_data_to_str(data, 'reason') or None
        with EventDatabase(event.uniq_id, write=True) as database:
            tournament.point_adjustments.set_manual_for_player(
                player.id, round, delta, reason, database
            )
        Message.success(request, _('Bonus / penalty points updated.'))
        return self._admin_event_pairings_render(
            PairingsAdminWebContext(request, tournament_id, round, reload_event=True)
        )

    @get(
        path='/team-point-adjustment/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}/{team_id:int}',
        name='admin-team-point-adjustment-modal',
    )
    async def htmx_admin_team_point_adjustment_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        team = tournament.teams_by_id.get(team_id)
        if team is None or team.tournament_id != tournament.id:
            raise NotFoundException(f'Team {team_id} not found.')
        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'team-point-adjustment',
                'pa_round': round,
                'pa_adjustment': self._team_point_adjustment_context(
                    tournament, team, round
                ),
            },
        )

    @patch(
        path='/team-point-adjustment/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}/{team_id:int}',
        name='admin-team-point-adjustment-set',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
        data=Body(media_type=RequestEncodingType.URL_ENCODED),
    )
    async def htmx_admin_team_point_adjustment_set(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_id: FromPath[int],
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        team = tournament.teams_by_id.get(team_id)
        if team is None or team.tournament_id != tournament.id:
            raise NotFoundException(f'Team {team_id} not found.')
        event = web_context.get_admin_event()
        mp_delta = WebContext.form_data_to_float(data, 'mp') or 0.0
        gp_delta = WebContext.form_data_to_float(data, 'gp') or 0.0
        # These travel in the TRF26 299 record, whose point fields are
        # ``[-]11.5`` — four columns, so a sign costs an integer digit.
        # A wider value would overflow the field and shift the rest of
        # the line, corrupting the file the pairing engine reads.
        if not all(
            MIN_POINT_ADJUSTMENT <= delta <= MAX_POINT_ADJUSTMENT
            for delta in (mp_delta, gp_delta)
        ):
            Message.error(
                request,
                _('Bonus / penalty points must be between {min} and {max}.').format(
                    min=f'{MIN_POINT_ADJUSTMENT:g}', max=f'{MAX_POINT_ADJUSTMENT:g}'
                ),
            )
            return self._admin_event_pairings_render(
                PairingsAdminWebContext(request, tournament_id, round)
            )
        reason = WebContext.form_data_to_str(data, 'reason') or None
        with EventDatabase(event.uniq_id, write=True) as database:
            tournament.point_adjustments.set_manual(
                team.id, round, mp_delta, gp_delta, reason, database
            )
        Message.success(request, _('Bonus / penalty points updated.'))
        web_context = PairingsAdminWebContext(
            request, tournament_id, round, reload_event=True
        )
        return self._admin_event_pairings_render(web_context)

    @delete(
        path='/team-pairing/unpair/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}/{team_board_id:int}',
        name='admin-pairings-unpair-team-board',
        guards=[TournamentActionGuard(AuthAction.UNPAIR_BOARD)],
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_unpair_team_board(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_board_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            action=PairingAction.MANUAL_UNPAIRING,
        )
        tournament = web_context.get_admin_tournament()
        team_board = tournament.team_boards_by_id.get(team_board_id)
        if team_board is None:
            raise NotFoundException(f'Team board {team_board_id} not found.')
        await web_context.snapshot_before_breach(SnapshotReason.BEFORE_UNPAIRING)
        tournament.record_games(JournalAction.BOARDS_UNPAIRED, round, [team_board])
        tournament.board_operations.unpair_team(team_board)
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            reload_event=True,
        )
        return self._admin_event_pairings_render(web_context)

    @get(
        path='/event/{event_uniq_id:str}/unpaired-modal/{tournament_id:int}/{round:int}/{player_id:int}',
        name='pairings-unpaired-player-modal',
    )
    async def htmx_pairings_unpaired_player_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        player_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request, tournament_id, round, player_id=player_id
        )
        tournament_player = web_context.get_admin_player()
        admin_tournament = web_context.get_admin_tournament()

        byes: int = 0
        for round_ in tournament_player.pairings:
            match tournament_player.pairings[round_].result:
                case Result.HALF_POINT_BYE:
                    byes += 1
                case Result.FULL_POINT_BYE:
                    byes += 2

        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'unpaired-player',
                'tournament_player': tournament_player,
                'exempt_tournament_player': next(
                    (
                        b.white_tournament_player
                        for b in web_context.admin_boards
                        if b.exempt
                    ),
                    None,
                ),
                'hpb_possible': byes < admin_tournament.max_byes,
            },
        )

    async def _admin_update_result(
        self,
        request: HTMXRequest,
        channels: ChannelsPlugin,
        tournament_id: int,
        round_: int,
        board_id: int,
        result: int,
        trigger_event: str | None = None,
        validate_result: bool = False,
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round_,
            board_id=board_id,
            action=None if validate_result else PairingAction.RESULT_UPDATE,
        )
        event = web_context.get_admin_event()
        tournament = web_context.get_admin_tournament()
        board = web_context.get_admin_board()

        is_team_forfeit_hole = board.team_forfeit_hole_pairing is not None
        if board.exempt and not is_team_forfeit_hole:
            return self._admin_event_pairings_render(web_context)

        target_board_id: int | None
        if result not in (Result.admin_imputable_results()):
            raise ClientException(f'Invalid result [{result}].')
        if is_team_forfeit_hole and result not in (
            Result.FORFEIT_WIN,
            Result.FORFEIT_LOSS,
            Result.DOUBLE_FORFEIT,
        ):
            raise ClientException(
                f'Board [{board_id}] has a forfeit hole, '
                f'it cannot take the result [{result}].'
            )
        if (
            result == Result.ADJOURNED
            and not tournament.pairing_system.supports_adjourned_games
        ):
            raise ClientException(
                f'Games cannot be adjourned in tournament [{tournament.id}].'
            )

        context = web_context.template_context

        if validate_result:
            if board.result != result:
                trigger_event = 'highlight_board_with_warning'
                context |= {'extra_row_class': 'highlight highlight-warning'}
                target_board_id = board_id
            else:
                target_board_id = self._next_board_id(
                    board, web_context.admin_filtered_boards
                )
        else:
            unlocked = request.query_params.get('unlock') == '1'
            if tournament.awaits_publication(round_) and not unlocked:
                # The board's modal explains the publication lock and
                # offers to lift it.
                return self._admin_event_pairings_render(
                    web_context,
                    {
                        'modal': 'pairing',
                        'board': board,
                        'unlock_results': False,
                    },
                )
            r = Result(result)
            breaches_adjournment = tournament.breaches_adjournment(board, r)
            if breaches_adjournment and not request.query_params.get('confirmed'):
                return self._admin_event_pairings_render(
                    web_context,
                    {
                        'modal': 'adjournment',
                        'adjourned_board': board,
                        'new_result': r,
                        'redirect_method': 'PUT',
                        'redirect_route': request.app.route_reverse(
                            'admin-pairings-set-result',
                            event_uniq_id=event.uniq_id,
                            tournament_id=tournament_id,
                            round=round_,
                            board_id=board_id,
                            result=result,
                        )
                        + '?confirmed=1'
                        + ('&unlock=1' if unlocked else ''),
                    },
                )
            if r.is_special_result:  # noqa: SIM102
                if message := plugin_manager.hook_for_event(
                    event, 'signal_special_result_set'
                )(tournament=tournament, result=r):
                    Message.warning(request, message)

            await web_context.snapshot_before_breach(
                SnapshotReason.BEFORE_RESULT_CHANGE
            )
            tournament.add_result(board, r)
            web_context.log_correction()
            if breaches_adjournment:
                web_context.log_adjournment(board.id)
            self.publish_new_user_results(
                channels, event.uniq_id, tournament.id, round_, [board]
            )
            target_board_id = self._next_board_id(
                board, web_context.admin_filtered_boards
            )
            # Refetch the context to get the new default_print_document etc.
            context = web_context.template_context

        if not web_context.requires_refresh:
            return HTMXTemplate(
                template_name='/admin/pairings/pairing_row_and_controls.html',
                context=context
                | {
                    'messages': Message.messages(web_context.request),
                },
                re_target='#round-next-button',
                re_swap='outerHTML',
                trigger_event=trigger_event,
                after='receive',
                params={'board_id': target_board_id},
            )

        return self._admin_event_pairings_render(web_context)

    @staticmethod
    def _next_board_id(board: Board, boards: list[Board]) -> int | None:
        return next((b.id for b in boards if b.index > board.index), None)

    @put(
        path='/pairing/set-result/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}/{board_id:int}/{result:int}',
        name='admin-pairings-set-result',
        guards=[SetResultGuard()],
    )
    async def htmx_admin_set_result(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
        tournament_id: FromPath[int],
        round: FromPath[int],
        board_id: FromPath[int],
        result: FromPath[int],
    ) -> Template:
        return await self._admin_update_result(
            request,
            channels,
            tournament_id=tournament_id,
            round_=round,
            board_id=board_id,
            result=result,
            trigger_event='close_modal',
        )

    @get(
        path='/event/{event_uniq_id:str}/extra-game/{tournament_id:int}/{round:int}'
        '/{team_board_id:int}/{extra_game_key:str}',
        name='admin-event-extra-game-modal',
    )
    async def htmx_admin_extra_game_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_board_id: FromPath[int],
        extra_game_key: FromPath[str],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'extra-game',
                'extra_game': self._extra_game(
                    web_context.get_admin_tournament(), team_board_id, extra_game_key
                ),
                'unlock_results': request.query_params.get('unlock') == '1',
            },
        )

    @staticmethod
    def _extra_game(
        tournament: Tournament, team_board_id: int, extra_game_key: str
    ) -> ExtraGame:
        team_board = tournament.team_boards_by_id.get(team_board_id)
        extra_game = team_board.extra_game(extra_game_key) if team_board else None
        if extra_game is None:
            raise NotFoundException(
                f'Extra game [{extra_game_key}] of team board [{team_board_id}] '
                f'not found.'
            )
        return extra_game

    async def _admin_update_extra_game_result(
        self,
        request: HTMXRequest,
        channels: ChannelsPlugin,
        tournament_id: int,
        round_: int,
        team_board_id: int,
        extra_game_key: str,
        white_result: Result,
        trigger_event: str | None = None,
        validate_result: bool = False,
    ) -> Template:
        """Record the result of a game a team match counts beyond its
        boards, or check the one it holds when *validate_result*, and put
        its row and the header of the match in place."""
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round_,
            action=None if validate_result else PairingAction.RESULT_UPDATE,
        )
        event = web_context.get_admin_event()
        tournament = web_context.get_admin_tournament()
        extra_game = self._extra_game(tournament, team_board_id, extra_game_key)
        if white_result not in EXTRA_GAME_RESULTS:
            raise ClientException(f'Invalid result [{white_result}].')
        if not extra_game.has_both_players:
            raise ClientException(
                f'The extra game [{extra_game.key}] has a player missing, '
                f'it cannot take a result.'
            )
        if tournament.round_is_locked(round_):
            raise ClientException(f'Round [{round_}] is locked.')

        context = web_context.template_context
        highlighted_row_id: str | None = None
        if validate_result:
            if extra_game.stored_result != white_result:
                trigger_event = 'highlight_board_with_warning'
                highlighted_row_id = extra_game.row_id
        else:
            unlocked = request.query_params.get('unlock') == '1'
            if tournament.awaits_publication(round_) and not unlocked:
                return self._admin_event_pairings_render(
                    web_context,
                    {
                        'modal': 'extra-game',
                        'extra_game': extra_game,
                        'unlock_results': False,
                    },
                )
            await web_context.snapshot_before_breach(
                SnapshotReason.BEFORE_RESULT_CHANGE
            )
            tournament.set_extra_game_result(extra_game, white_result)
            self.publish_new_user_results(
                channels,
                event.uniq_id,
                tournament.id,
                round_,
                extra_game.team_board.boards,
            )
            context = web_context.template_context

        if web_context.requires_refresh:
            return self._admin_event_pairings_render(web_context)
        return HTMXTemplate(
            template_name='/admin/pairings/extra_game_row_and_controls.html',
            context=context
            | {
                'messages': Message.messages(web_context.request),
                'team_board': extra_game.team_board,
                'highlighted_row_id': highlighted_row_id,
            },
            re_target='#round-next-button',
            re_swap='outerHTML',
            trigger_event=trigger_event,
            after='receive',
            params={'board_id': highlighted_row_id},
        )

    @put(
        path='/pairing/set-extra-game-result/{event_uniq_id:str}/{tournament_id:int}'
        '/{round:int}/{team_board_id:int}/{extra_game_key:str}/{result:int}',
        name='admin-pairings-set-extra-game-result',
        guards=[SetExtraGameResultGuard()],
    )
    async def htmx_admin_set_extra_game_result(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_board_id: FromPath[int],
        extra_game_key: FromPath[str],
        result: FromPath[int],
    ) -> Template:
        return await self._admin_update_extra_game_result(
            request,
            channels,
            tournament_id=tournament_id,
            round_=round,
            team_board_id=team_board_id,
            extra_game_key=extra_game_key,
            white_result=Result(result),
            trigger_event='close_modal',
        )

    async def _admin_set_extra_game_result_hotkey(
        self,
        request: HTMXRequest,
        channels: ChannelsPlugin,
        tournament_id: int,
        round_: int,
        team_board_id: int,
        extra_game_key: str,
        key: str,
        validate_result: bool,
    ) -> Template:
        """The keys of a board, for a game a team match counts beyond its
        boards: team A is on the left whatever its colour."""
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round_
        )
        tournament = web_context.get_admin_tournament()
        extra_game = self._extra_game(tournament, team_board_id, extra_game_key)
        left_is_white = extra_game.team_a_is_white
        match key:
            case 'Digit0' | 'Numpad0':
                result = Result.NO_RESULT
            case 'Digit1' | 'Numpad1':
                result = Result.WIN if left_is_white else Result.LOSS
            case 'Digit2' | 'Numpad2':
                result = Result.LOSS if left_is_white else Result.WIN
            case 'Digit3' | 'Numpad3':
                result = Result.DRAW
            case _:
                return HTMXTemplate(
                    template_name='/common/empty.html',
                    re_swap='none',
                )
        if not validate_result:
            permission_handler = tournament.pairing_system.permission_handler
            if PairingAction.RESULT_UPDATE in (
                permission_handler.existing_actions(web_context.round_status)
            ) and PairingAction.RESULT_UPDATE not in (
                permission_handler.allowed_actions(
                    web_context.round_status,
                    web_context.unlocked_level,
                    tournament.fide_mode,
                )
            ):
                return self._warning_modal_render(
                    web_context,
                    PairingAction.RESULT_UPDATE,
                    'PUT',
                    request.app.route_reverse(
                        'admin-pairings-set-extra-game-result',
                        event_uniq_id=web_context.get_admin_event().uniq_id,
                        tournament_id=tournament_id,
                        round=round_,
                        team_board_id=team_board_id,
                        extra_game_key=extra_game_key,
                        result=result.value,
                    ),
                    {'overwrite_mode': True},
                )
        return await self._admin_update_extra_game_result(
            request,
            channels,
            tournament_id=tournament_id,
            round_=round_,
            team_board_id=team_board_id,
            extra_game_key=extra_game_key,
            white_result=result,
            validate_result=validate_result,
        )

    @delete(
        path='/pairing/unpair/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}/{board_id:int}',
        name='admin-pairings-unpair-board',
        guards=[TournamentActionGuard(AuthAction.UNPAIR_BOARD)],
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_unpair(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        board_id: FromPath[int],
    ) -> Template:
        web_context: PairingsAdminWebContext = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            board_id=board_id,
            action=PairingAction.MANUAL_UNPAIRING,
        )
        board = web_context.get_admin_board()
        tournament = web_context.get_admin_tournament()
        await web_context.snapshot_before_breach(SnapshotReason.BEFORE_UNPAIRING)
        tournament.record_games(JournalAction.BOARDS_UNPAIRED, round, [board])
        tournament.board_operations.unpair([board])

        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            board_id=board_id,
            reload_event=True,
        )
        return self._admin_event_pairings_render(web_context)

    @patch(
        path='/pairing/permute/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}/{board_id:int}',
        name='admin-pairings-permute',
        guards=[TournamentActionGuard(AuthAction.PERMUTE_BOARD)],
    )
    async def htmx_admin_permute(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        board_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            board_id=board_id,
            action=PairingAction.COLOR_PERMUTE,
        )
        board = web_context.get_admin_board()
        tournament = web_context.get_admin_tournament()
        white = board.optional_white_tournament_player
        black = board.black_tournament_player
        if white is not None and black is not None and tournament.fide_mode:
            warning = self._absolute_criteria_warning(
                web_context,
                colour_violations(tournament, web_context.admin_round, black, white),
            )
            if warning is not None:
                return warning
        await web_context.snapshot_before_breach(SnapshotReason.BEFORE_COLOUR_SWAP)
        board.permute_colors()
        if (
            white is not None
            and black is not None
            and tournament.fide_mode
            and both_against_preference(web_context.admin_round, black, white)
        ):
            return self._admin_event_pairings_render(
                web_context,
                {
                    'modal': 'information',
                    'information_messages': [
                        self._both_against_preference_message(black, white)
                    ],
                },
            )
        return self._admin_event_pairings_render(web_context)

    @put(
        path='/pairing/knockout-team-winner/{event_uniq_id:str}'
        '/{tournament_id:int}/{round:int}/{team_board_id:int}/{team_id:int}',
        name='admin-pairings-knockout-team-winner',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
    )
    async def htmx_admin_set_knockout_team_winner(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_board_id: FromPath[int],
        team_id: FromPath[int],
    ) -> Template:
        # ``team_id`` 0 clears the designation (back to a pending play-off).
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        tournament = web_context.get_admin_tournament()
        tournament.knockout.set_team_match_winner(team_board_id, team_id or None)
        if (team_board := tournament.team_boards_by_id.get(team_board_id)) is not None:
            team = tournament.teams_by_id.get(team_id) if team_id else None
            tournament.record(
                JournalAction.KNOCKOUT_WINNER,
                round,
                team_id=team_id or None,
                data={
                    'board': team_board.display_number,
                    'winner': team.name if team else None,
                },
            )
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round, reload_event=True
        )
        return self._admin_event_pairings_render(web_context)

    @put(
        path='/pairing/knockout-player-winner/{event_uniq_id:str}'
        '/{tournament_id:int}/{round:int}/{board_id:int}/{player_id:int}',
        name='admin-pairings-knockout-player-winner',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
    )
    async def htmx_admin_set_knockout_player_winner(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        board_id: FromPath[int],
        player_id: FromPath[int],
    ) -> Template:
        # ``player_id`` 0 clears the designation (back to a pending play-off).
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        tournament = web_context.get_admin_tournament()
        tournament.knockout.set_player_match_winner(board_id, player_id or None)
        if (board := tournament.boards_by_id.get(board_id)) is not None:
            player = tournament.tournament_players_by_id.get(player_id)
            tournament.record(
                JournalAction.KNOCKOUT_WINNER,
                round,
                board_id=board_id,
                player_id=player_id or None,
                data={
                    'board': board.number,
                    'winner': player.full_name if player else None,
                },
            )
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round, reload_event=True
        )
        return self._admin_event_pairings_render(web_context)

    @put(
        path='/pairing/set-result-hotkey/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-set-result-hotkey',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
        data=Body(media_type=RequestEncodingType.URL_ENCODED),
    )
    async def htmx_admin_set_result_hotkey(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
        tournament_id: FromPath[int],
        round: FromPath[int],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        key: str = data['key']
        if extra_game_row := parse_extra_game_row_id(data['board_id']):
            return await self._admin_set_extra_game_result_hotkey(
                request,
                channels,
                tournament_id,
                round,
                *extra_game_row,
                key,
                data['validate_result'] == 'true',
            )
        board_id: int = int(data['board_id'])
        # Team rows use team_a/team_b order; stored results are white-relative.
        event = BaseEventAdminWebContext(request).get_admin_event()
        left_is_white = True
        if event.is_team_event:
            web_context = PairingsAdminWebContext(
                request, tournament_id=tournament_id, round_=round, board_id=board_id
            )
            tournament = web_context.get_admin_tournament()
            board = tournament.boards_by_id.get(board_id)
            team_board_id = (
                board.stored_board.team_board_id if board is not None else None
            )
            if board is not None and team_board_id is not None:
                team_board = tournament.team_boards_by_id.get(team_board_id)
                if team_board is not None:
                    team_a_id = team_board.stored_team_board.team_a_id
                    white_tp = board.optional_white_tournament_player
                    black_tp = board.black_tournament_player
                    if white_tp is not None:
                        left_is_white = white_tp.team_id == team_a_id
                    elif black_tp is not None:
                        left_is_white = black_tp.team_id != team_a_id
        result: Result | None = None
        match key:
            case 'Digit0' | 'Numpad0':
                result = Result.NO_RESULT
            case 'Digit1' | 'Numpad1':
                result = Result.WIN if left_is_white else Result.LOSS
            case 'Digit2' | 'Numpad2':
                result = Result.LOSS if left_is_white else Result.WIN
            case 'Digit3' | 'Numpad3':
                result = Result.DRAW
            case 'KeyA':
                result = Result.ADJOURNED
            case _:
                return HTMXTemplate(
                    template_name='/common/empty.html',
                    re_swap='none',
                )
        assert result is not None
        if result.is_adjourned:
            client = BaseEventAdminWebContext(request).client
            if not client.action_allowed_for_tournament(
                AuthAction.SET_SPECIAL_RESULTS, tournament_id
            ):
                raise PermissionDeniedException(
                    f'This client cannot record the result [{result.value}].'
                )
        validate_result = data['validate_result'] == 'true'
        if not validate_result:
            web_context = PairingsAdminWebContext(
                request, tournament_id=tournament_id, round_=round, board_id=board_id
            )
            tournament = web_context.get_admin_tournament()
            permission_handler = tournament.pairing_system.permission_handler
            if (
                not web_context.updates_adjourned_game(PairingAction.RESULT_UPDATE)
                and PairingAction.RESULT_UPDATE
                in (permission_handler.existing_actions(web_context.round_status))
                and PairingAction.RESULT_UPDATE
                not in (
                    permission_handler.allowed_actions(
                        web_context.round_status,
                        web_context.unlocked_level,
                        tournament.fide_mode,
                    )
                )
            ):
                return self._warning_modal_render(
                    web_context,
                    PairingAction.RESULT_UPDATE,
                    'PUT',
                    request.app.route_reverse(
                        'admin-pairings-set-result',
                        event_uniq_id=web_context.get_admin_event().uniq_id,
                        tournament_id=tournament_id,
                        round=round,
                        board_id=board_id,
                        result=result.value,
                    ),
                    {'overwrite_mode': True},
                )
        return await self._admin_update_result(
            request,
            channels,
            tournament_id=tournament_id,
            round_=round,
            board_id=board_id,
            result=result,
            validate_result=validate_result,
        )

    @patch(
        path=(
            '/pairing/swap-board-player/{event_uniq_id:str}/{tournament_id:int}'
            '/{round:int}/{board_id:int}/{side:str}'
        ),
        name='admin-pairings-swap-board-player',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
        data=Body(media_type=RequestEncodingType.URL_ENCODED),
    )
    async def htmx_admin_swap_board_player(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        board_id: FromPath[int],
        side: FromPath[str],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        if side not in ('W', 'B'):
            raise ClientException(f'Invalid side [{side}].')
        this_side: Literal['white', 'black'] = 'white' if side == 'W' else 'black'
        try:
            new_player_id = int(data.get('new_player_id', '0') or '0')
        except ValueError:
            raise ClientException('Invalid new_player_id.') from None

        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            board_id=board_id,
        )
        event = web_context.get_admin_event()
        tournament = web_context.get_admin_tournament()
        this_board = web_context.get_admin_board()

        if not event.is_team_event:
            raise ClientException('Lineup swap only allowed in team events.')

        team_board_id = this_board.stored_board.team_board_id
        if team_board_id is None:
            raise ClientException('Board is not part of a team match.')
        team_board = tournament.team_boards_by_id[team_board_id]

        side_team = self._team_owning_side(
            tournament, team_board, this_board.index, side
        )
        if side_team is None:
            raise ClientException('Cannot determine team for this side at this slot.')

        old_player_id = (
            this_board.stored_board.white_player_id
            if this_side == 'white'
            else this_board.stored_board.black_player_id
        )

        # Punch a hole.
        if new_player_id == 0:
            if old_player_id is None:
                return self._admin_event_pairings_render(web_context)
            self._punch_lineup_hole_for_team(
                event, tournament, this_board, team_board, side_team, old_player_id
            )
            side_team.record(JournalAction.LINEUP_CHANGED, round)
            return self._admin_event_pairings_render(web_context)

        # Fill a hole.
        if old_player_id is None:
            new_tp = tournament.tournament_players_by_id.get(new_player_id)
            if new_tp is None or new_tp.team_id != side_team.id:
                raise ClientException('Picked player is not in this team.')
            self._fill_lineup_hole(
                event,
                tournament,
                this_board,
                team_board,
                side_team,
                this_side,
                new_tp,
            )
            side_team.record(JournalAction.LINEUP_CHANGED, round)
            return self._admin_event_pairings_render(web_context)

        new_player = event.players_by_id.get(new_player_id)
        if new_player is None or new_player.team_id != side_team.id:
            raise ClientException('New player is not in this team.')

        if old_player_id == new_player_id:
            return self._admin_event_pairings_render(web_context)

        # Locate the new player on another board of this team match
        # (they're already in the lineup; the dropdown's "Bench"
        # branch is what the hole-fill path handles).
        other_board: Board | None = None
        for board in team_board.boards:
            if board.id == this_board.id:
                continue
            if (
                board.stored_board.white_player_id == new_player_id
                or board.stored_board.black_player_id == new_player_id
            ):
                other_board = board
                break
        if other_board is None:
            raise ClientException('New player is not currently in this team match.')

        new_player_tp = tournament.tournament_players_by_id[new_player_id]
        # Vacate both slots, then drop the new player into the chosen
        # one. The displaced (old) player leaves the round lineup
        # entirely; the source slot becomes a hole.
        self._punch_lineup_hole_for_team(
            event, tournament, this_board, team_board, side_team, old_player_id
        )
        self._punch_lineup_hole_for_team(
            event, tournament, other_board, team_board, side_team, new_player_id
        )
        self._fill_lineup_hole(
            event,
            tournament,
            this_board,
            team_board,
            side_team,
            this_side,
            new_player_tp,
        )
        side_team.record(JournalAction.LINEUP_CHANGED, round)
        return self._admin_event_pairings_render(web_context)

    @staticmethod
    def _team_owning_side(
        tournament: Tournament,
        team_board: TeamBoard,
        board_index: int,
        side: str,
    ) -> Team | None:
        """Which team owns physical side ``side`` ('W' / 'B') on the
        board at ``board_index`` of ``team_board``, as the pairing
        system seats the match."""
        return tournament.pairing_variation.engine.team_seat_owner(
            tournament,
            team_board,
            board_index,
            'white' if side == 'W' else 'black',
        )

    @staticmethod
    def _team_lineup_slot(
        tournament: Tournament,
        team_board: TeamBoard,
        side_team: Team,
        board_index: int,
    ) -> int:
        """The lineup slot ``side_team`` fills by seating a player on
        the board at ``board_index``."""
        return tournament.pairing_variation.engine.team_board_slots(
            tournament, team_board, side_team.id
        ).get(board_index, board_index)

    @staticmethod
    def _punch_lineup_hole_for_team(
        event: Event,
        tournament: Tournament,
        this_board: Board,
        team_board: TeamBoard,
        side_team: Team,
        side_player_id: int,
    ) -> None:
        """Remove ``side_team``'s player from this board's slot.
        Leaves an index gap in the team's lineup. The physical side
        the player was on becomes ``NULL`` on the board (no flip).
        Both sides empty ⇒ delete the board."""
        round_ = this_board.round
        slot = PairingsAdminController._team_lineup_slot(
            tournament, team_board, side_team, this_board.index
        )
        w_id = this_board.stored_board.white_player_id
        physical_side: Literal['white', 'black'] = (
            'white' if side_player_id == w_id else 'black'
        )
        side_tp = tournament.tournament_players_by_id[side_player_id]
        with EventDatabase(event.uniq_id, write=True) as database:
            # The boards are the lineup once the round is paired: a
            # baseline read off the stored chain would reconcile a team
            # that has holes but no stored lineup against players who
            # are not on its boards.
            lineup_slots: list[int | None] = [
                p.id if p is not None else None
                for p in (
                    side_team.round_board_slots(round_)
                    or side_team.effective_round_slots(round_)
                )
            ]
            if 0 <= slot < len(lineup_slots):
                lineup_slots[slot] = None
            side_team.set_round_lineup(round_, lineup_slots, database)
            side_pairing = side_tp.pairings_by_round[round_]
            # Update (don't delete) the pairing: the
            # ``delete_board_on_pairing_delete`` trigger would
            # otherwise nuke this slot's board (cascading to the
            # opponent's pairing too). Clearing ``board_id`` first
            # lets the player look "unpaired" without losing the slot.
            side_pairing.stored_pairing.result = Result.NO_RESULT.value
            side_pairing.stored_pairing.board_id = None
            side_pairing.stored_pairing.effective_points = None
            side_pairing.stored_pairing.illegal_moves = 0
            side_pairing.update(database)
            if physical_side == 'white':
                this_board.white_player_id = None
            else:
                this_board.black_player_id = None
            # Keep the board even when both sides become empty so the
            # slot remains visible in the team block and can be
            # re-filled from either team.
            database.update_stored_board(this_board.stored_board)
            opp_id = (
                this_board.stored_board.black_player_id
                if physical_side == 'white'
                else this_board.stored_board.white_player_id
            )
            if opp_id is not None:
                opp_tp = tournament.tournament_players_by_id[opp_id]
                opp_pairing = opp_tp.pairings_by_round[round_]
                # Opposing player now has no opponent → forfeit win,
                # mirroring the lineup-hole branch in ``create_boards``.
                opp_pairing.stored_pairing.result = Result.FORFEIT_WIN.value
                opp_pairing.stored_pairing.effective_points = None
                opp_pairing.stored_pairing.illegal_moves = 0
                opp_pairing.update(database)
            this_board.set_last_result_update(Result.NO_RESULT, database)

    @staticmethod
    def _fill_lineup_hole(
        event: Event,
        tournament: Tournament,
        this_board: Board,
        team_board: TeamBoard,
        side_team: Team,
        physical_side: Literal['white', 'black'],
        new_player_tp: TournamentPlayer,
    ) -> None:
        """Put ``new_player_tp`` on the ``physical_side`` of
        ``this_board`` (its current value must be ``NULL`` — a hole)
        and add the player to ``side_team``'s round lineup at this
        slot. No swap, no reshape: the chip-colour matches the
        physical side everywhere."""
        round_ = this_board.round
        slot = PairingsAdminController._team_lineup_slot(
            tournament, team_board, side_team, this_board.index
        )
        with EventDatabase(event.uniq_id, write=True) as database:
            # The boards are the lineup once the round is paired: a
            # baseline read off the stored chain would reconcile a team
            # that has holes but no stored lineup against players who
            # are not on its boards.
            lineup_slots: list[int | None] = [
                p.id if p is not None else None
                for p in (
                    side_team.round_board_slots(round_)
                    or side_team.effective_round_slots(round_)
                )
            ]
            if 0 <= slot < len(lineup_slots):
                lineup_slots[slot] = new_player_tp.id
            side_team.set_round_lineup(round_, lineup_slots, database)
            this_board.replace_player(
                new_player_tp,
                physical_side,
            )
            database.update_stored_board(this_board.stored_board)
            new_pairing = new_player_tp.pairings_by_round[round_]
            new_pairing.stored_pairing.result = Result.NO_RESULT.value
            new_pairing.stored_pairing.board_id = this_board.id
            new_pairing.stored_pairing.effective_points = None
            new_pairing.stored_pairing.illegal_moves = 0
            new_pairing.update(database)
            opp_id = (
                this_board.stored_board.black_player_id
                if physical_side == 'white'
                else this_board.stored_board.white_player_id
            )
            if opp_id is not None:
                opp_tp = tournament.tournament_players_by_id[opp_id]
                opp_pairing = opp_tp.pairings_by_round[round_]
                opp_pairing.stored_pairing.result = Result.NO_RESULT.value
                opp_pairing.stored_pairing.effective_points = None
                opp_pairing.stored_pairing.illegal_moves = 0
                opp_pairing.update(database)
            this_board.set_last_result_update(Result.NO_RESULT, database)

    @patch(
        path=(
            '/pairings-player-check-in-out/{event_uniq_id:str}/{tournament_id:int}'
            '/{round:int}/{player_id:int}'
        ),
        name='pairings-player-check-in-out',
        guards=[TournamentActionGuard(AuthAction.CHECK_IN_PLAYERS)],
    )
    async def htmx_pairings_player_check_in_out(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
        tournament_id: FromPath[int],
        player_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            player_id=player_id,
            round_=round,
        )
        player = web_context.get_admin_player()
        tournament = player.single_tournament
        tournament.check_in_player(player, not player.check_in)
        PlayerAdminController.publish_new_checkin(channels, tournament, [player.id])
        message = _('Player [{player}] marked as "{status}".').format(
            player=player.full_name,
            status=_('Present') if player.check_in else _('Absent'),
        )
        Message.success(request, message)
        web_context.reload_unpaired_player_lists()
        return self._admin_event_pairings_render(web_context)

    @patch(
        path=(
            '/pairings-player-return-to-tournament/{event_uniq_id:str}/{tournament_id:int}'
            '/{round:int}/{player_id:int}'
        ),
        name='pairings-player-return-to-tournament',
        guards=[TournamentActionGuard(AuthAction.SET_ZPB)],
    )
    async def htmx_pairings_player_return_to_tournament(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        player_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            player_id=player_id,
            round_=round,
        )
        player = web_context.get_admin_player()
        tournament = player.single_tournament
        tournament.set_player_participation(player)
        message = _('Player [{player}] has returned to the tournament.').format(
            player=player.full_name
        )
        Message.success(request, message)
        web_context.reload_unpaired_player_lists()
        return self._admin_event_pairings_render(web_context)

    @patch(
        path=(
            '/pairings/set-player-zpb/{event_uniq_id:str}/'
            '{tournament_id:int}/{player_id:int}/{round:int}'
        ),
        name='pairings-set-player-zpb',
        guards=[TournamentActionGuard(AuthAction.SET_ZPB)],
    )
    async def htmx_set_player_zpb(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        player_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            player_id=player_id,
            action=PairingAction.BYE_UPDATE,
        )
        tournament = web_context.get_admin_tournament()
        player = web_context.get_admin_player()
        await web_context.snapshot_before_breach(SnapshotReason.BEFORE_BYE_CHANGE)
        tournament.set_player_byes(player, {round: Result.ZERO_POINT_BYE})
        message = _('Zero-Point Bye attributed to player [{player}].').format(
            player=player.full_name
        )
        Message.success(request, message)
        web_context.reload_unpaired_player_lists()
        return self._admin_event_pairings_render(web_context)

    @patch(
        path=(
            '/pairings/set-player-hpb/{event_uniq_id:str}/'
            '{tournament_id:int}/{player_id:int}/{round:int}'
        ),
        name='pairings-set-player-hpb',
        guards=[TournamentActionGuard(AuthAction.SET_HPB)],
    )
    async def htmx_set_player_hpb(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        player_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            player_id=player_id,
            action=PairingAction.BYE_UPDATE,
        )
        tournament = web_context.get_admin_tournament()
        player = web_context.get_admin_player()
        byes: int = 0
        for pairing in player.pairings.values():
            match pairing.result:
                case Result.HALF_POINT_BYE:
                    byes += 1
                case Result.FULL_POINT_BYE:
                    byes += 2
        if not player.byes_allowed:
            Message.error(
                request,
                _('Player [{player_name}] is not eligible for byes.').format(
                    player_name=player.full_name
                ),
            )
            return self._admin_event_pairings_render(web_context)
        if byes >= tournament.max_byes:
            Message.error(
                request,
                _('Too many byes for player [{player_name}].').format(
                    player_name=player.full_name
                ),
            )
            return self._admin_event_pairings_render(web_context)
        message = _('Half-Point Bye attributed to player [{player}].').format(
            player=player.full_name
        )
        await web_context.snapshot_before_breach(SnapshotReason.BEFORE_BYE_CHANGE)
        tournament.set_player_byes(player, {round: Result.HALF_POINT_BYE})
        Message.success(request, message)
        web_context.reload_unpaired_player_lists()
        return self._admin_event_pairings_render(web_context)

    @patch(
        path=(
            '/pairings/cancel-player-bye/{event_uniq_id:str}/'
            '{tournament_id:int}/{player_id:int}/{round:int}'
        ),
        name='pairings-cancel-player-bye',
        guards=[TournamentActionGuard(AuthAction.SET_ZPB)],
    )
    async def htmx_cancel_bye(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        player_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            player_id=player_id,
            action=PairingAction.BYE_UPDATE,
        )
        tournament = web_context.get_admin_tournament()
        player = web_context.get_admin_player()
        await web_context.snapshot_before_breach(SnapshotReason.BEFORE_BYE_CHANGE)
        tournament.set_player_byes(player, {round: Result.NO_RESULT})
        message = _('Player [{player}] has returned for this round.').format(
            player=player.full_name
        )
        Message.success(request, message)
        web_context.reload_unpaired_player_lists()
        return self._admin_event_pairings_render(web_context)

    @get(
        path='/event/{event_uniq_id:str}/unpaired-team-modal/{tournament_id:int}/{round:int}/{team_id:int}',
        name='pairings-unpaired-team-modal',
    )
    async def htmx_pairings_unpaired_team_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        admin_tournament = web_context.get_admin_tournament()
        if not admin_tournament.pairing_system.show_unpaired_team_modal:
            raise NotFoundException(
                'Team status is not editable for this pairing system.'
            )
        team = admin_tournament.teams_by_id.get(team_id)
        if team is None:
            raise NotFoundException(f'Team {team_id} not found.')
        exempt_team_board = next(
            (
                tb
                for tb in admin_tournament.get_round_team_boards(round)
                if tb.stored_team_board.team_b_id is None
                and tb.stored_team_board.bye_type not in TeamByeType.manual_bye_types()
            ),
            None,
        )
        exempt_team = (
            exempt_team_board.team_a
            if exempt_team_board is not None
            and exempt_team_board.stored_team_board.team_a_id != team_id
            else None
        )
        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'unpaired-team',
                'admin_team': team,
                'admin_team_bye_type': team.round_bye_type(round),
                'exempt_team': exempt_team,
            },
        )

    async def _set_team_bye(
        self,
        request: HTMXRequest,
        tournament_id: int,
        round: int,
        team_id: int,
        bye_type: str | None,
        success_message: str,
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            action=PairingAction.BYE_UPDATE,
        )
        admin_tournament = web_context.get_admin_tournament()
        if not admin_tournament.pairing_system.show_unpaired_team_modal:
            raise NotFoundException(
                'Team byes are not available for this pairing system.'
            )
        team = admin_tournament.teams_by_id.get(team_id)
        if team is None:
            raise NotFoundException(f'Team {team_id} not found.')
        await web_context.snapshot_before_breach(SnapshotReason.BEFORE_BYE_CHANGE)
        with EventDatabase(admin_tournament.event.uniq_id, write=True) as db:
            team.set_round_bye(round, bye_type, db)
        Message.success(request, success_message.format(team=team.name))
        web_context.reload_unpaired_team_lists()
        return self._admin_event_pairings_render(web_context)

    @patch(
        path=(
            '/pairings/set-team-zpb/{event_uniq_id:str}/'
            '{tournament_id:int}/{team_id:int}/{round:int}'
        ),
        name='pairings-set-team-zpb',
        guards=[TournamentActionGuard(AuthAction.SET_ZPB)],
    )
    async def htmx_set_team_zpb(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_id: FromPath[int],
    ) -> Template:
        return await self._set_team_bye(
            request,
            tournament_id,
            round,
            team_id,
            TeamByeType.ZPB,
            _('Zero-Point Bye attributed to team [{team}].'),
        )

    @patch(
        path=(
            '/pairings/set-team-hpb/{event_uniq_id:str}/'
            '{tournament_id:int}/{team_id:int}/{round:int}'
        ),
        name='pairings-set-team-hpb',
        guards=[TournamentActionGuard(AuthAction.SET_HPB)],
    )
    async def htmx_set_team_hpb(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_id: FromPath[int],
    ) -> Template:
        return await self._set_team_bye(
            request,
            tournament_id,
            round,
            team_id,
            TeamByeType.HPB,
            _('Half-Point Bye attributed to team [{team}].'),
        )

    @patch(
        path=(
            '/pairings/cancel-team-bye/{event_uniq_id:str}/'
            '{tournament_id:int}/{team_id:int}/{round:int}'
        ),
        name='pairings-cancel-team-bye',
        guards=[TournamentActionGuard(AuthAction.SET_ZPB)],
    )
    async def htmx_cancel_team_bye(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_id: FromPath[int],
    ) -> Template:
        return await self._set_team_bye(
            request,
            tournament_id,
            round,
            team_id,
            None,
            _('Team [{team}] has returned for this round.'),
        )

    @patch(
        path=(
            '/pairings/pair-team/{event_uniq_id:str}/'
            '{tournament_id:int}/{team_id:int}/{round:int}'
        ),
        name='admin-pairings-pair-team',
        guards=[TournamentActionGuard(AuthAction.MANUALLY_PAIR_PLAYERS)],
    )
    async def htmx_admin_pair_team(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            action=PairingAction.MANUAL_PAIRING,
        )
        pairing_round = web_context.admin_round or 1
        tournament = web_context.get_admin_tournament()
        await web_context.snapshot_before_breach(SnapshotReason.BEFORE_MANUAL_PAIRING)
        team = tournament.teams_by_id.get(team_id)
        if team is None:
            raise NotFoundException(f'Team {team_id} not found.')
        exempt_team_board = next(
            (
                tb
                for tb in tournament.get_round_team_boards(pairing_round)
                if tb.stored_team_board.team_b_id is None
                and tb.stored_team_board.bye_type not in TeamByeType.manual_bye_types()
            ),
            None,
        )
        exempt_team = (
            exempt_team_board.team_a
            if exempt_team_board is not None
            and exempt_team_board.stored_team_board.team_a_id != team.id
            else None
        )
        if exempt_team is not None and tournament.fide_mode:
            warning = self._absolute_criteria_warning(
                web_context,
                team_pairing_violations(tournament, pairing_round, exempt_team, team),
            )
            if warning is not None:
                return warning
        tb = tournament.board_operations.pair_teams(pairing_round, team.id)
        tournament.record(
            JournalAction.BOARD_PAIRED,
            pairing_round,
            team_id=team.id,
            data={
                'games': [
                    [exempt_team.name, team.name]
                    if exempt_team is not None
                    else [team.name, None]
                ]
            },
        )
        if exempt_team is not None:
            message = _(
                'Team [{team}] has been paired against [{opponent}] at board #{board}.'
            ).format(
                team=team.name,
                opponent=exempt_team.name,
                board=tb.display_number,
            )
        else:
            message = _('Pairing-Allocated Bye assigned to team [{team}].').format(
                team=team.name
            )
        Message.success(request, message)
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            reload_event=True,
        )
        return self._admin_event_pairings_render(web_context)

    @patch(
        path=(
            '/pairings/pair-player/{event_uniq_id:str}/'
            '{tournament_id:int}/{player_id:int}/{round:int}'
        ),
        name='admin-pairings-pair-player',
        guards=[TournamentActionGuard(AuthAction.MANUALLY_PAIR_PLAYERS)],
    )
    async def htmx_admin_pair_player(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        player_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            player_id=player_id,
            action=PairingAction.MANUAL_PAIRING,
        )
        pairing_round = web_context.admin_round or 1
        tournament = web_context.get_admin_tournament()
        await web_context.snapshot_before_breach(SnapshotReason.BEFORE_MANUAL_PAIRING)
        tournament_player = web_context.get_admin_player()
        # The waiting opponent is the player on the awaiting bye board, not a
        # settled forfeit hole (also black-less) — matching create_round_pairing.
        pab_board = tournament.board_operations.pab_board(pairing_round)
        exempt_tournament_player = (
            pab_board.optional_white_tournament_player if pab_board else None
        )
        information_messages: list[str] = []
        if exempt_tournament_player is not None:
            if tournament.fide_mode:
                warning = self._absolute_criteria_warning(
                    web_context,
                    pairing_violations(
                        tournament,
                        pairing_round,
                        exempt_tournament_player,
                        tournament_player,
                    ),
                )
                if warning is not None:
                    return warning
                if both_against_preference(
                    pairing_round, exempt_tournament_player, tournament_player
                ):
                    information_messages.append(
                        self._both_against_preference_message(
                            exempt_tournament_player, tournament_player
                        )
                    )
            board = tournament.board_operations.pair(
                pairing_round,
                exempt_tournament_player.id,
                tournament_player.id,
            )
            tournament.record(
                JournalAction.BOARD_PAIRED,
                pairing_round,
                board_id=board.id,
                player_id=tournament_player.id,
                data={
                    'games': [
                        [
                            exempt_tournament_player.full_name,
                            tournament_player.full_name,
                        ]
                    ]
                },
            )
            message = _(
                'Player [{player}] has been paired against '
                '[{opponent}] at board #{board}.'
            ).format(
                player=tournament_player.full_name,
                opponent=exempt_tournament_player.full_name,
                board=board.number,
            )
        else:
            if tournament.fide_mode:
                warning = self._absolute_criteria_warning(
                    web_context,
                    bye_eligibility_violations(tournament_player, pairing_round),
                )
                if warning is not None:
                    return warning
            board = tournament.board_operations.pair(
                pairing_round,
                tournament_player.id,
                None,
            )
            tournament.record(
                JournalAction.BOARD_PAIRED,
                pairing_round,
                board_id=board.id,
                player_id=tournament_player.id,
                data={'games': [[tournament_player.full_name, None]]},
            )
            message = _('Pairing-Allocated Bye assigned to player [{player}].').format(
                player=tournament_player.full_name
            )
        Message.success(request, message)
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            player_id=tournament_player.id,
            reload_event=True,
        )
        return self._admin_event_pairings_render(
            web_context,
            {'modal': 'information', 'information_messages': information_messages}
            if information_messages
            else None,
        )

    @patch(
        path=(
            '/pairings/pair-flat/{event_uniq_id:str}/'
            '{tournament_id:int}/{first:str}/{second:str}/{round:int}'
        ),
        name='admin-pairings-pair-flat',
        guards=[TournamentActionGuard(AuthAction.MANUALLY_PAIR_PLAYERS)],
    )
    async def htmx_admin_pair_flat(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        first: FromPath[str],
        second: FromPath[str],
    ) -> Template:
        """Flat (Molter) manual pairing from the sidebar's select-then-pick
        flow. ``first``/``second`` are tokens: ``p<id>`` for a player,
        ``h<index>`` for an empty table cell (hole). The first selection is
        white, the second black; one player + a hole ⇒ forfeit win."""
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            action=PairingAction.MANUAL_PAIRING,
        )
        pairing_round = web_context.admin_round or 1
        tournament = web_context.get_admin_tournament()
        await web_context.snapshot_before_breach(SnapshotReason.BEFORE_MANUAL_PAIRING)

        def _parse(token: str) -> tuple[str, int]:
            return token[0], int(token[1:])

        try:
            (kind1, value1), (kind2, value2) = _parse(first), _parse(second)
            if kind1 == 'h' and kind2 == 'h':
                raise SharlyChessException(
                    _('Pick at least one player — two empty tables cannot pair.')
                )
            white_id = value1 if kind1 == 'p' else None
            black_id = value2 if kind2 == 'p' else None
            if kind1 == 'h':
                index = value1
            elif kind2 == 'h':
                index = value2
            else:
                index = tournament.board_operations.first_unused_index(pairing_round)
            tournament.board_operations.create_flat_manual(
                pairing_round, white_id, black_id, index
            )
            tournament.record(
                JournalAction.BOARD_PAIRED,
                pairing_round,
                data={
                    'games': [
                        [
                            tournament.tournament_players_by_id[player_id].full_name
                            if player_id is not None
                            else None
                            for player_id in (white_id, black_id)
                        ]
                    ]
                },
            )
            Message.success(request, _('Pairing added.'))
        except (SharlyChessException, ValueError, KeyError, IndexError) as error:
            Message.error(request, str(error) or _('Could not add the pairing.'))
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            reload_event=True,
        )
        return self._admin_event_pairings_render(web_context)

    @post(
        path='/pairings/set-all-present/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-set-all-present',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_pairings_set_all_present(
        self,
        channels: NamedDependency[ChannelsPlugin],
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
        )
        tournament = web_context.get_admin_tournament()
        tournament.check_in_all_players(True)
        PlayerAdminController.publish_new_checkin(channels, tournament, None)
        Message.success(request, _('All players marked as "Present".'))
        web_context.reload_unpaired_player_lists()
        return self._admin_event_pairings_render(web_context)

    @staticmethod
    def _rounds_schedule_mismatch(tournament: Tournament) -> int | None:
        """The count the pairing system will actually play when it differs from
        the number of rounds the arbiter laid a schedule over, else ``None``.

        Only for systems that settle their own count (a knock-out, a
        round-robin): the field is pre-filled with the worked-out count but may
        be overridden to build a schedule. A stored override that no longer
        matches what the system will play is surfaced before pairing so the
        arbiter can confirm."""
        if not tournament.pairing_variation.sets_its_own_round_count:
            return None
        scheduled = tournament.stored_tournament.rounds
        if not scheduled:  # 0 means "let the system decide" — no override
            return None
        # A rule set locking the count to the system's leaves the arbiter
        # no override: the stored value is the last pairing's count.
        rule_set = tournament.rule_set
        if (
            rule_set is not None
            and rule_set.rounds_for_pairing(
                tournament.pairing_system.id, tournament.pairing_variation.id
            )
            == 0
        ):
            return None
        calculated = tournament.automatic_rounds
        if calculated is None or calculated == scheduled:
            return None
        return calculated

    async def _generate_round_pairings(
        self, web_context: PairingsAdminWebContext, confirmed: bool = False
    ) -> Template:
        tournament = web_context.get_admin_tournament()
        round_ = web_context.admin_round
        request = web_context.request
        # Before the first round is drawn, warn if the schedule was laid over a
        # different number of rounds than the system will actually play. Every
        # generate path (direct, with-settings) funnels through here.
        if not confirmed and not tournament.has_pairings:
            calculated = self._rounds_schedule_mismatch(tournament)
            if calculated is not None:
                return self._admin_event_pairings_render(
                    web_context,
                    {
                        'modal': 'rounds-schedule-mismatch',
                        'scheduled_rounds': tournament.stored_tournament.rounds,
                        'calculated_rounds': calculated,
                    },
                )
        adjourned_boards: list[Board] = []
        async with pairing_engine_run(tournament) as stored_tournament:
            await SnapshotScheduler.snapshot_before_async(
                tournament.event.uniq_id,
                SnapshotReason.BEFORE_PAIRING,
                round_,
                tournament.id,
            )
            error = await asyncio.to_thread(
                stored_tournament.generate_round_pairings, round_
            )
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament.id,
            round_=round_,
            reload_event=True,
        )
        if error:
            Message.error(request, error)
        else:
            tournament = web_context.get_admin_tournament()
            if (
                web_context.pair_and_publish
                and not tournament.pairing_system.predetermined_pairings
                and web_context.client.can_publish_pairings(tournament.id)
                and tournament.can_publish_round(round_)
            ):
                tournament.set_published_round(round_)
                Message.success(
                    request, _('Pairings successfully generated and published.')
                )
            else:
                Message.success(request, _('Pairings successfully generated.'))
            adjourned_boards = tournament.adjourned_boards(before_round=round_)
        if adjourned_boards:
            return self._admin_event_pairings_render(
                web_context,
                {
                    'modal': 'information',
                    'information_messages': self._adjourned_games_messages(
                        round_, adjourned_boards
                    ),
                },
            )
        return self._admin_event_pairings_render(web_context)

    @staticmethod
    def _adjourned_games_messages(round_: int, boards: list[Board]) -> list[str]:
        return [
            ngettext(
                'Round {round} was paired with an adjourned game counting as a draw:',
                'Round {round} was paired with {count} adjourned games counting as '
                'draws:',
                len(boards),
            ).format(round=round_, count=len(boards)),
            *(board.round_and_players_str for board in boards),
        ]

    @post(
        path='/pairings/generate/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='generate-round-pairings',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_generate_round_pairings(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        confirmed: FromQuery[bool] = False,
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
        )
        if not web_context.get_admin_tournament().round_has_pairings(
            web_context.admin_round
        ):
            # Claim the action only while there is a round to pair: a second
            # submission of the same draw arrives once the round is paired,
            # and the pairing engine answers it plainly rather than as a
            # request for an action the round no longer has.
            web_context = PairingsAdminWebContext(
                request,
                tournament_id=tournament_id,
                round_=round,
                action=PairingAction.FULL_PAIRING,
            )
        tournament = web_context.get_admin_tournament()
        tournament.set_valid_pairing_settings()
        return await self._generate_round_pairings(web_context, confirmed=confirmed)

    @post(
        path='/pairings/generate-partial/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='generate-round-partial-pairings',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_generate_round_partial_pairings(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            action=PairingAction.PARTIAL_PAIRING,
        )
        tournament = web_context.get_admin_tournament()
        tournament.set_valid_pairing_settings()
        round_ = web_context.admin_round
        async with pairing_engine_run(tournament) as tournament:
            error = await asyncio.to_thread(
                tournament.pairing_variation.engine.generate_pairings,
                tournament,
                round_,
                True,
            )
            unpaired_count = 0
            round_has_pab = False
            if not error:
                tournament.record_round_paired(round_, partial=True)
                unpaired_count = sum(
                    player.pairings[round_].needs_pairing
                    for player in tournament.tournament_players
                )
                round_has_pab = tournament.round_has_pab(round_)
        if error:
            Message.error(request, error)
        else:
            if unpaired_count:
                if unpaired_count == 1:
                    reason = (
                        _('PAB is already assigned')
                        if round_has_pab
                        else _('player already received a PAB in a previous round')
                    )
                else:
                    reason = _('some already played each other')
                Message.warning(
                    request,
                    ' '.join(
                        [
                            _('Complementary pairings generated.'),
                            ngettext(
                                '{players} player remain unpaired',
                                '{players} players remain unpaired',
                                unpaired_count,
                            ).format(players=unpaired_count),
                            f'({reason}).',
                        ]
                    ),
                )
            else:
                Message.success(
                    request,
                    _('Complementary pairings successfully generated!'),
                )

        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            reload_event=True,
        )
        return self._admin_event_pairings_render(web_context)

    @staticmethod
    def _generate_all_round_pairings(tournament: Tournament) -> str:
        for round_ in range(1, tournament.rounds + 1):
            if error := tournament.pairing_variation.engine.generate_pairings(
                tournament, round_
            ):
                return error
            tournament.record_round_paired(round_)
        return ''

    @post(
        path='/pairings/generate/{event_uniq_id:str}/{tournament_id:int}',
        name='generate-tournament-pairings',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_generate_tournament_pairings(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        tournament_id: FromPath[int],
        confirmed: FromQuery[bool] = False,
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id=tournament_id)
        tournament = web_context.get_admin_tournament()

        # The settings were saved (and the schedule-mismatch confirmed) on the
        # first pass; the mismatch modal re-posts with confirmed=true and no
        # settings body, so don't re-save then.
        if not confirmed:
            if errors := tournament.get_pairing_settings_data_errors(data):
                return self._render_pairings_settings_modal(web_context, data, errors)
            self._save_pairing_settings_data(tournament, data)
            if not tournament.has_pairings:
                calculated = self._rounds_schedule_mismatch(tournament)
                if calculated is not None:
                    return self._admin_event_pairings_render(
                        web_context,
                        {
                            'modal': 'rounds-schedule-mismatch',
                            'scheduled_rounds': tournament.stored_tournament.rounds,
                            'calculated_rounds': calculated,
                        },
                    )
        async with pairing_engine_run(tournament) as tournament:
            await SnapshotScheduler.snapshot_before_async(
                tournament.event.uniq_id,
                SnapshotReason.BEFORE_PAIRING,
                tournament_id=tournament.id,
            )
            error = await asyncio.to_thread(
                self._generate_all_round_pairings, tournament
            )
        if error:
            Message.error(request, error)
        else:
            Message.success(
                request,
                _(
                    'Pairings generated for all rounds of tournament [{tournament}].'
                ).format(tournament=tournament.name),
            )

        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, reload_event=True
        )
        return self._admin_event_pairings_render(web_context)

    @post(
        path='/pairings/unpair/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-unpair-round',
        guards=[TournamentActionGuard(AuthAction.UNPAIR_ROUND)],
    )
    async def admin_pairings_unpair(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        # Unpairing is idempotent: a round with nothing left to unpair must
        # not error. FULL_UNPAIRING is only valid while the round is the
        # current one, and unpairing empties it — so the round then reads as
        # "next" (nothing paired ⇒ current round drops back). A repeat or
        # double-submitted request would fail the action check on that empty
        # round, so skip the action entirely when there is nothing to unpair.
        peek_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        peek_tournament = peek_context.get_admin_tournament()
        if peek_tournament.round_has_pairings(round):
            web_context = PairingsAdminWebContext(
                request,
                tournament_id=tournament_id,
                round_=round,
                action=PairingAction.FULL_UNPAIRING,
            )
            tournament = web_context.get_admin_tournament()
            await SnapshotScheduler.snapshot_before_async(
                tournament.event.uniq_id,
                SnapshotReason.BEFORE_UNPAIRING,
                web_context.admin_round,
                tournament.id,
            )
            tournament.board_operations.unpair(web_context.admin_boards)
            tournament.record(JournalAction.ROUND_UNPAIRED, round)
            # A fully-unpaired round loses its prohibited-pairing snapshot;
            # re-pairing writes a fresh one.
            with EventDatabase(tournament.event.uniq_id, True) as database:
                tournament.prohibited_pairings.delete_snapshot(round, database)
            tournament.cancel_manual_pairing(round)

        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            reload_event=True,
        )
        return self._admin_event_pairings_render(web_context)

    @post(
        path='/pairings/unpair-tournament/{event_uniq_id:str}/{tournament_id:int}',
        name='admin-pairings-unpair-tournament',
        guards=[TournamentActionGuard(AuthAction.UNPAIR_ROUND)],
    )
    async def admin_pairings_unpair_tournament(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id=tournament_id)
        tournament = web_context.get_admin_tournament()
        await SnapshotScheduler.snapshot_before_async(
            tournament.event.uniq_id,
            SnapshotReason.BEFORE_UNPAIRING,
            tournament_id=tournament.id,
        )
        tournament.board_operations.unpair(list(tournament.boards_by_id.values()))
        tournament.record(JournalAction.ROUND_UNPAIRED, data={'all': True})
        if (manual_pairing_round := tournament.manual_pairing_round) is not None:
            tournament.cancel_manual_pairing(manual_pairing_round)

        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, reload_event=True
        )
        return self._admin_event_pairings_render(web_context)

    # -------------------------------------------------------------------------
    # Round-robin schedule
    # -------------------------------------------------------------------------

    def _schedule_render(
        self,
        request: HTMXRequest,
        tournament_id: int,
        round_: int,
        change: Callable[[RoundRobinScheduleEditor], str | None],
        while_editing: bool = True,
        success_message: str | None = None,
    ) -> Template:
        """Apply *change* to the schedule of the tournament, then render
        the round, telling the user what went wrong if anything did."""
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round_
        )
        editor = web_context.schedule_editor
        if editor is None:
            raise ClientException(
                f'Tournament [{tournament_id}] is not paired from a schedule.'
            )
        if while_editing and not editor.editing:
            Message.error(request, _('The schedule is not being edited.'))
        elif error := change(editor):
            Message.error(request, error)
        elif success_message:
            Message.success(request, success_message)
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round_, reload_event=True
        )
        return self._admin_event_pairings_render(web_context)

    @post(
        path='/pairings/schedule/edit/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-schedule-edit',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def admin_pairings_schedule_edit(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        def start(editor: RoundRobinScheduleEditor) -> str | None:
            if editor.editing:
                return None
            if not editor.can_start:
                return _('Pair the tournament before editing its schedule.')
            if editor.every_round_locked:
                return _('Every round is paired: unpair a round to change its matches.')
            editor.start()
            return None

        return self._schedule_render(
            request, tournament_id, round, start, while_editing=False
        )

    @post(
        path='/pairings/schedule/place/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-schedule-place',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def admin_pairings_schedule_place(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        try:
            seat = int(data['table']), int(data['side'])
            member = int(data['member']) if data.get('member') else None
        except KeyError, ValueError:
            raise ClientException('Invalid seat or participant.') from None

        return self._schedule_render(
            request,
            tournament_id,
            round,
            lambda editor: editor.place(round, seat, member),
        )

    @post(
        path=(
            '/pairings/schedule/swap-colours/{event_uniq_id:str}/{tournament_id:int}'
            '/{round:int}/{table:int}'
        ),
        name='admin-pairings-schedule-swap-colours',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def admin_pairings_schedule_swap_colours(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        table: FromPath[int],
    ) -> Template:
        return self._schedule_render(
            request,
            tournament_id,
            round,
            lambda editor: editor.swap_colours(round, table),
        )

    @post(
        path='/pairings/schedule/fill-berger/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-schedule-fill-berger',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def admin_pairings_schedule_fill_berger(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        return self._schedule_render(
            request,
            tournament_id,
            round,
            lambda editor: editor.fill_from_berger_tables(),
        )

    @post(
        path='/pairings/schedule/clear/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-schedule-clear',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def admin_pairings_schedule_clear(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        def clear(editor: RoundRobinScheduleEditor) -> None:
            editor.clear()

        return self._schedule_render(request, tournament_id, round, clear)

    @post(
        path='/pairings/schedule/cancel/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-schedule-cancel',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def admin_pairings_schedule_cancel(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        def cancel(editor: RoundRobinScheduleEditor) -> None:
            editor.cancel()
            SessionSchedulePlayedGamesUnlocked(request, editor.tournament).set(False)

        return self._schedule_render(request, tournament_id, round, cancel)

    @get(
        path=(
            '/pairings/schedule/confirm-modal/{event_uniq_id:str}/{tournament_id:int}'
            '/{round:int}/{action:str}'
        ),
        name='admin-pairings-schedule-confirm-modal',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def admin_pairings_schedule_confirm_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        action: FromPath[str],
    ) -> Template:
        if action not in ('clear', 'unlock', 'force'):
            raise NotFoundException(f'Unknown schedule action [{action}]')
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        return self._admin_event_pairings_render(
            web_context, {'modal': 'schedule-confirm', 'schedule_action': action}
        )

    @post(
        path=(
            '/pairings/schedule/unlock-played-games/{event_uniq_id:str}'
            '/{tournament_id:int}/{round:int}'
        ),
        name='admin-pairings-schedule-unlock-played-games',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def admin_pairings_schedule_unlock_played_games(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        def unlock(editor: RoundRobinScheduleEditor) -> str | None:
            if editor.is_team or not editor.tournament.has_results:
                return _('There are no games played to change.')
            SessionSchedulePlayedGamesUnlocked(request, editor.tournament).set(True)
            return None

        return self._schedule_render(request, tournament_id, round, unlock)

    @post(
        path='/pairings/schedule/save/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-schedule-save',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def admin_pairings_schedule_save(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        force: FromQuery[bool] = False,
    ) -> Template:
        def save(editor: RoundRobinScheduleEditor) -> str | None:
            variation_id = editor.tournament.pairing_variation.id
            if error := editor.save(force=force):
                return error
            SessionSchedulePlayedGamesUnlocked(request, editor.tournament).set(False)
            if editor.tournament.pairing_variation.id != variation_id:
                Message.success(
                    request,
                    _(
                        'The schedule has been saved. It no longer follows the '
                        'Berger tables: the tournament now uses a custom schedule.'
                    ),
                )
            else:
                Message.success(request, _('The schedule has been saved.'))
            if len(editor.results_to_enter) == 1:
                Message.warning(
                    request,
                    _(
                        'The results of games changed in round {round} could '
                        'not be kept: enter them again.'
                    ).format(round=str(editor.results_to_enter[0])),
                )
            elif len(editor.results_to_enter) > 1:
                Message.warning(
                    request,
                    _(
                        'The results of games changed in rounds {rounds} could '
                        'not be kept: enter them again.'
                    ).format(rounds=', '.join(map(str, editor.results_to_enter))),
                )
            return None

        return self._schedule_render(request, tournament_id, round, save)

    @get(
        path=(
            '/pairings/warning-modal/{event_uniq_id:str}/{tournament_id:int}'
            '/{round:int}/{action:str}/{redirect_method:str}/{redirect_route:path}'
        ),
        name='admin-pairings-warning-modal',
    )
    async def admin_pairings_warning_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        action: FromPath[str],
        redirect_method: FromPath[str],
        redirect_route: FromPath[str],
    ) -> Template:
        try:
            protected_action = PairingAction(action)
        except ValueError:
            raise NotFoundException(f'Unknown pairing action [{action}]') from None
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        permission_handler = tournament.pairing_system.permission_handler
        if protected_action not in permission_handler.existing_actions(
            web_context.round_status
        ):
            # The action is impossible at this round status (e.g. a stale
            # page after the round changed) — report rather than crash.
            Message.error(
                request,
                _('This action is not possible for this round.'),
            )
            return self._admin_event_pairings_render(web_context)
        manual_pairing_round = tournament.manual_pairing_round
        if (
            manual_pairing_round is not None
            and manual_pairing_round != round
            and starts_manual_pairing(
                protected_action, web_context.round_status, tournament.fide_mode
            )
        ):
            return self._admin_event_pairings_render(
                web_context,
                {
                    'modal': 'information',
                    'information_messages': [
                        _(
                            'The pairings of round {round} are being edited: '
                            'validate or cancel them before changing the '
                            'pairings of another round.'
                        ).format(round=manual_pairing_round)
                    ],
                },
            )
        return self._warning_modal_render(
            web_context, protected_action, redirect_method, redirect_route
        )

    @staticmethod
    def _both_against_preference_message(
        white: TournamentPlayer, black: TournamentPlayer
    ) -> str:
        return _(
            '[{white}] and [{black}] both play the colour '
            'opposite to the one they should have.'
        ).format(white=white.full_name, black=black.full_name)

    @classmethod
    def _absolute_criteria_warning(
        cls, web_context: PairingsAdminWebContext, violations: list[str]
    ) -> Template | None:
        """The page asking to confirm a pairing breaking *violations*, unless
        there is none or it was confirmed."""
        request = web_context.request
        if not violations or request.query_params.get('confirmed'):
            return None
        return cls._admin_event_pairings_render(
            web_context,
            {
                'modal': 'absolute-criteria',
                'violations': violations,
                'redirect_method': request.method,
                'redirect_route': f'{request.url.path}?confirmed=1',
            },
        )

    @classmethod
    def _warning_modal_render(
        cls,
        web_context: PairingsAdminWebContext,
        action: PairingAction,
        redirect_method: str,
        redirect_route: str,
        template_context: dict[str, Any] | None = None,
    ) -> Template:
        """The page with the warning *action* raises, whose confirmation
        sends *redirect_method* to *redirect_route*."""
        tournament = web_context.get_admin_tournament()
        required_level = tournament.pairing_system.permission_handler.required_level(
            web_context.round_status, action
        )
        return cls._admin_event_pairings_render(
            web_context,
            {
                'modal': 'warning',
                'action': action,
                'warning_level': required_level.effective(tournament.fide_mode),
                'starts_manual_pairing': starts_manual_pairing(
                    action, web_context.round_status, tournament.fide_mode
                ),
                'redirect_method': redirect_method,
                'redirect_route': redirect_route,
            }
            | (template_context or {}),
        )

    @post(
        path='/pairings/validate-manual-pairing/{event_uniq_id:str}'
        '/{tournament_id:int}/{round:int}',
        name='admin-pairings-validate-manual-pairing',
        guards=[TournamentActionGuard(AuthAction.MANUALLY_PAIR_PLAYERS)],
    )
    async def admin_pairings_validate_manual_pairing(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        """End the manual pairing of round *round*, checking its pairings
        against the pairing engine's: a difference, or a bye given against
        the rules, is a pairing integrity breach, confirmed and logged."""
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        if tournament.manual_pairing_round != round:
            return self._admin_event_pairings_render(web_context)
        actual = round_pairs(tournament, round)
        start = tournament.manual_pairing_start_pairs
        bye_problems = (
            []
            if tournament.is_team_tournament
            else [
                problem
                for first, second in changed_pairs(start, actual, actual)
                if second is None
                for problem in bye_violations(
                    tournament, round, tournament.tournament_players_by_id[first]
                )
            ]
        )
        engine_error: str | None = None
        try:
            expected = tournament.pairing_variation.engine.expected_round_pairs(
                tournament, round
            )
        except SharlyChessException as sce:
            logger.exception(sce)
            engine_error = getattr(sce, 'detail', '') or _('no reason was given.')
            expected = set()
        missing, extra = differing_pairs(start, actual, expected)
        if not (bye_problems or missing or extra or engine_error):
            tournament.end_manual_pairing()
            Message.success(
                request,
                _('The pairings of round {round} match the pairing engine.').format(
                    round=round
                ),
            )
            return self._admin_event_pairings_render(
                PairingsAdminWebContext(
                    request, tournament_id, round, reload_event=True
                )
            )
        if not request.query_params.get('confirmed'):
            return self._admin_event_pairings_render(
                web_context,
                {
                    'modal': 'manual-pairing-check',
                    'bye_problems': bye_problems,
                    'engine_error': engine_error,
                    'engine_pairs': pair_labels(tournament, missing),
                    'arbiter_pairs': pair_labels(tournament, extra),
                    'seat_rows': seat_rows(
                        tournament, moved_member_seats(start, actual, expected)
                    ),
                },
            )
        tournament.end_manual_pairing(
            Pibe(
                PibeType.MPA,
                round,
                f'{describe_pairs(tournament, missing)} => '
                f'{describe_pairs(tournament, extra)}',
            )
            if missing or extra
            else None
        )
        Message.warning(
            request,
            _('The pairings of round {round} have been validated.').format(round=round),
        )
        return self._admin_event_pairings_render(
            PairingsAdminWebContext(request, tournament_id, round, reload_event=True)
        )

    @post(
        path='/pairings/cancel-manual-pairing/{event_uniq_id:str}'
        '/{tournament_id:int}/{round:int}',
        name='admin-pairings-cancel-manual-pairing',
        guards=[TournamentActionGuard(AuthAction.MANUALLY_PAIR_PLAYERS)],
    )
    async def admin_pairings_cancel_manual_pairing(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        """Put the boards of round *round* back as they were when its manual
        pairing started, and end it."""
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        if (
            tournament.manual_pairing_round != round
            or not tournament.can_restore_manual_pairing
        ):
            return self._admin_event_pairings_render(web_context)
        start_boards = tournament.manual_pairing_start_boards
        # Results entered while editing stand on the boards that are unchanged.
        result_by_pair = {
            (board.stored_board.white_player_id, board.stored_board.black_player_id): (
                board.result
            )
            for board in tournament.get_round_boards(round)
            if board.stored_board.black_player_id is not None and not board.no_result
        }
        with not_journaled('the round put back as it was, journaled as one'):
            tournament.board_operations.unpair(tournament.get_round_boards(round))
            tournament = PairingsAdminWebContext(
                request, tournament_id, round, reload_event=True
            ).get_admin_tournament()
            if start_boards:
                tournament.board_operations.create(
                    [stored_board for stored_board, _result in start_boards],
                    round,
                    tournament.pairing_variation.engine.pab_result,
                )
                tournament = PairingsAdminWebContext(
                    request, tournament_id, round, reload_event=True
                ).get_admin_tournament()
                for stored_board, start_result in start_boards:
                    if stored_board.black_player_id is None:
                        continue
                    pair = (stored_board.white_player_id, stored_board.black_player_id)
                    result = result_by_pair.get(pair, start_result)
                    if result == Result.NO_RESULT:
                        continue
                    board = next(
                        board
                        for board in tournament.get_round_boards(round)
                        if (
                            board.stored_board.white_player_id,
                            board.stored_board.black_player_id,
                        )
                        == pair
                    )
                    tournament.add_result(board, result)
            tournament.end_manual_pairing()
        tournament.record(JournalAction.MANUAL_PAIRING_CANCELLED, round)
        Message.success(
            request,
            _('The pairings of round {round} are back as they were.').format(
                round=round
            ),
        )
        return self._admin_event_pairings_render(
            PairingsAdminWebContext(request, tournament_id, round, reload_event=True)
        )

    @post(
        path='/pairings/unlock/{event_uniq_id:str}/{tournament_id:int}'
        '/{round:int}/{action:str}',
        name='admin-pairings-unlock',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
    )
    async def admin_pairings_unlock(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        action: FromPath[str],
    ) -> Template:
        try:
            unlocked_action = PairingAction(action)
        except ValueError:
            raise NotFoundException(f'Unknown pairing action [{action}]') from None
        web_context = PairingsAdminWebContext(
            request, tournament_id, round, action=unlocked_action
        )
        return self._admin_event_pairings_render(web_context)

    @get(
        path='/pairings/unfinished-round-modal/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-unfinished-round-modal',
    )
    async def admin_pairings_unfinished_round_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
        )

        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'unfinished-round',
                'unpaired_count': len(web_context.admin_unpaired),
                'hole_count': len(web_context.admin_unpaired_holes),
                'absent_count': len(web_context.admin_absent_players),
                'no_result_board_count': len(
                    [
                        board
                        for board in web_context.admin_boards
                        if board.result == Result.NO_RESULT
                        # A board with a hole on either side is a forfeit,
                        # not a pending result.
                        and board.stored_board.white_player_id is not None
                        and board.stored_board.black_player_id is not None
                    ]
                ),
            },
        )

    @get(
        path='/pairings/ratings-warning-modal/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-ratings-warning-modal',
    )
    async def htmx_pairings_ratings_warning_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)

        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'pairing-ratings-warning',
                'data_sources': DataSourceManager().active_objects(),
            },
        )

    @get(
        path='/pairings/absents-modal/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-absents-modal',
    )
    async def htmx_pairings_absents_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = await asyncio.to_thread(
            PairingsAdminWebContext,
            request,
            tournament_id,
            round,
            load_check_in_data=True,
        )
        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'pairing-absents',
            },
        )

    @get(
        path='/pairings/team-absents-modal/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-team-absents-modal',
    )
    async def htmx_pairings_team_absents_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'pairing-team-absents',
            },
        )

    @patch(
        path='/pairings/team-toggle-check-in/{event_uniq_id:str}/{tournament_id:int}/{round:int}/{team_id:int}',
        name='pairings-team-toggle-check-in',
        guards=[TournamentActionGuard(AuthAction.CHECK_IN_PLAYERS)],
    )
    async def htmx_pairings_team_toggle_check_in(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
        tournament_id: FromPath[int],
        round: FromPath[int],
        team_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        team = tournament.teams_by_id.get(team_id)
        if team is None:
            raise NotFoundException(f'Team {team_id} not found.')
        tournament.check_in_team(team, not team.check_in)
        PlayerAdminController.publish_new_checkin(
            channels, tournament, [player.id for player in team.players]
        )
        web_context = PairingsAdminWebContext(
            request, tournament_id, round, reload_event=True
        )
        return self._admin_event_pairings_render(web_context)

    @post(
        path='/pairings/set-all-teams-present/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-set-all-teams-present',
        guards=[TournamentActionGuard(AuthAction.CHECK_IN_PLAYERS)],
    )
    async def htmx_pairings_set_all_teams_present(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        tournament.check_in_all_teams(True)
        PlayerAdminController.publish_new_checkin(channels, tournament, None)
        return self._admin_event_pairings_render(web_context)

    @post(
        path='/pairings/validate-team-absents/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-validate-team-absents',
        guards=[TournamentActionGuard(AuthAction.CHECK_IN_PLAYERS)],
    )
    async def htmx_pairings_validate_team_absents(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        tournament = web_context.get_admin_tournament()
        present_teams = [
            team
            for team in web_context.admin_team_absent
            if data.get(f'team_{team.id}') == 'present'
        ]
        for team in present_teams:
            tournament.check_in_team(team, True)
        if present_teams:
            PlayerAdminController.publish_new_checkin(
                channels,
                tournament,
                [player.id for team in present_teams for player in team.players],
            )
        if round == 1 and tournament.pairing_variation.settings:
            return self._render_pairings_settings_modal(web_context)
        return await self._generate_round_pairings(web_context)

    @classmethod
    def _render_pairings_settings_modal(
        cls,
        web_context: PairingsAdminWebContext,
        data: dict[str, str] | None = None,
        errors: dict[str, str] | None = None,
        for_pairing: bool = True,
    ) -> Template:
        """The pairing settings, either as the last step before pairing
        (*for_pairing*, the modal that opens on the first pairing) or on
        their own, so they can be prepared ahead of time.

        Prepared on their own they are read-only once anything has been
        paired: the settings are baked into the pairings already made,
        so changing them then would describe a tournament that was never
        played.
        """
        tournament = web_context.get_admin_tournament()
        if data is None:
            data = {}
            for setting in tournament.pairing_variation.settings:
                data |= setting.get_form_data(tournament)
            errors = tournament.get_pairing_settings_data_errors(data)

        template_context = {
            'modal': 'pairing-settings',
            'pairing_settings': tournament.pairing_variation.settings,
            'r1_present_pairing_numbers': [
                player.pairing_number
                for player in tournament.players
                if player.pairings_by_round[1].needs_pairing
            ],
            'data': data,
            'errors': errors or {},
            'settings_for_pairing': for_pairing,
            'settings_read_only': (
                not for_pairing
                and tournament.has_pairings
                and tournament.pairing_system.lock_settings_after_first_pairing
            ),
        }
        return cls._admin_event_pairings_render(web_context, template_context)

    @get(
        path='/pairings/settings-modal/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-settings-modal',
    )
    async def htmx_pairings_settings_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        configure: FromQuery[bool] = False,
    ) -> Template:
        """*configure* opens the settings on their own, to be prepared
        before the first pairing; without it this is the step the pairing
        flow goes through."""
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        return self._render_pairings_settings_modal(
            web_context, for_pairing=not configure
        )

    @post(
        path='/pairings/settings-save/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-settings-save',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_pairings_settings_save(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template | ClientRefresh:
        """Store the settings without pairing, so they can be prepared
        ahead of the first round."""
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        tournament = web_context.get_admin_tournament()
        if errors := tournament.get_pairing_settings_data_errors(data):
            return self._render_pairings_settings_modal(
                web_context, data, errors, for_pairing=False
            )
        self._save_pairing_settings_data(tournament, data, for_pairing=False)
        if tournament.has_pairings:
            # Once rounds are paired the settings feed the standings (a
            # Keizer re-derives every score from them), so a full refresh
            # is needed for the new figures to reach every view, not just
            # the pairings tab.
            return ClientRefresh()
        return self._admin_event_pairings_render(web_context, {})

    @post(
        path='/pairings/generate-with-settings/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='generate-round-pairings-with-settings',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_generate_round_pairings_with_settings(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
        )
        tournament = web_context.get_admin_tournament()
        if errors := tournament.get_pairing_settings_data_errors(data):
            return self._render_pairings_settings_modal(web_context, data, errors)

        self._save_pairing_settings_data(tournament, data)
        return await self._generate_round_pairings(web_context)

    @post(
        path='/pairings/settings-action/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-settings-action',
    )
    async def htmx_pairings_settings_action(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        """Re-render the pairing settings after one of their own buttons
        has been pressed. The settings decide what the action does; the
        values are only rendered back, never saved."""
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        tournament = web_context.get_admin_tournament()
        for setting in tournament.pairing_variation.settings:
            data = setting.apply_action(tournament, data)
        return self._render_pairings_settings_modal(
            web_context, data, tournament.get_pairing_settings_data_errors(data)
        )

    @post(
        path='/pairings/settings-print-check/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-settings-print-check',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_pairings_settings_print_check(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        tournament_id: FromPath[int],
        round: FromPath[int],
        for_pairing: FromQuery[bool] = False,
    ) -> Template:
        """Check the settings of the form before their rules are printed:
        the errors are shown in the form, as when saving, otherwise the
        client is asked to print them."""
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        tournament = web_context.get_admin_tournament()
        if errors := tournament.get_pairing_settings_data_errors(data):
            return self._render_pairings_settings_modal(
                web_context, data, errors, for_pairing=for_pairing
            )
        return HTMXTemplate(
            template_name='/common/empty.html',
            re_swap='none',
            trigger_event='do_print_pairing_settings',
            after='receive',
            params={
                'url': request.app.route_reverse(
                    'pairings-settings-print',
                    event_uniq_id=tournament.event.uniq_id,
                    tournament_id=tournament_id,
                    round=round,
                )
            },
        )

    @post(
        path='/pairings/settings-print/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-settings-print',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_pairings_settings_print(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template | Response[str]:
        """Print the acceleration rules with the settings of the form,
        which are not saved. The form is checked beforehand by
        ``pairings-settings-print-check``."""
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        tournament = web_context.get_admin_tournament()
        if tournament.get_pairing_settings_data_errors(data):
            return Response(
                _('Correct the pairing settings before printing the rules.'),
                media_type=MediaType.TEXT,
            )
        document = AccelerationRulesPrintDocument(
            web_context.client,
            [TournamentPrintOption(tournament.event, tournament.id)],
        )
        with tournament.previewing_pairing_settings(
            self._pairing_settings_from_data(tournament, data)
        ):
            document_context = document.template_context
        return Template(
            template_name=document.template_name,
            context=web_context.template_context
            | {'document': document}
            | document_context
            | export_toolbar_context(request, tournament.event),
        )

    @staticmethod
    def _pairing_settings_from_data(
        tournament: Tournament, data: dict[str, str]
    ) -> dict[str, Any]:
        return {
            setting.id: setting.to_stored_value(setting.from_form_data(data))
            for setting in tournament.pairing_variation.settings
        }

    @classmethod
    def _save_pairing_settings_data(
        cls, tournament: Tournament, data: dict[str, str], for_pairing: bool = True
    ) -> None:
        stored_settings: dict[str, Any] = {}
        for setting in tournament.pairing_variation.settings:
            if not for_pairing and setting.is_left_to_pairing(data):
                continue
            stored_settings[setting.id] = setting.to_stored_value(
                setting.from_form_data(data)
            )
        tournament.update_pairing_settings(stored_settings)

    @post(
        path='/pairings/validate-absents/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-validate-absents',
        guards=[TournamentActionGuard(AuthAction.SET_ZPB)],
    )
    async def htmx_pairings_validate_absents(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = await asyncio.to_thread(
            PairingsAdminWebContext,
            request,
            tournament_id=tournament_id,
            round_=round,
            load_check_in_data=True,
        )
        tournament = web_context.get_admin_tournament()
        absent_players = web_context.admin_absent_players
        choices: dict[int, str | None]
        if len(absent_players) > tournament.player_count / 2:
            choices = {
                player.id: 'present' if 'over_50_present' in data else 'zpb'
                for player in absent_players
            }
        else:
            choices = {
                player.id: data.get(f'player_{player.id}') for player in absent_players
            }
        self._set_absent_players_aside(tournament, round, absent_players, choices)
        if round == 1 and tournament.pairing_variation.settings:
            return self._render_pairings_settings_modal(web_context)
        return await self._generate_round_pairings(web_context)

    @put(
        path='/pairings/publish/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-publish-round',
        guards=[TournamentActionGuard(AuthAction.PUBLISH_PAIRINGS)],
    )
    async def htmx_admin_pairings_publish_round(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        tournament = web_context.get_admin_tournament()
        if tournament.can_publish_round(round):
            tournament.set_published_round(round)
            Message.success(
                request,
                _('The pairings of round {round} have been published.').format(
                    round=round
                ),
            )
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round, reload_event=True
        )
        return self._admin_event_pairings_render(web_context)

    @put(
        path='/pairings/unpublish/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-unpublish-round',
        guards=[TournamentActionGuard(AuthAction.PUBLISH_PAIRINGS)],
    )
    async def htmx_admin_pairings_unpublish_round(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round
        )
        tournament = web_context.get_admin_tournament()
        if tournament.can_unpublish_round(round):
            tournament.set_published_round(round - 1)
            Message.success(
                request,
                _('The pairings of round {round} have been unpublished.').format(
                    round=round
                ),
            )
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round, reload_event=True
        )
        return self._admin_event_pairings_render(web_context)

    # -------------------------------------------------------------------------
    # All the tournaments at once
    # -------------------------------------------------------------------------

    @staticmethod
    def _set_absent_players_aside(
        tournament: Tournament,
        round_: int,
        absent_players: list[TournamentPlayer],
        choices: Mapping[int, str | None],
    ) -> None:
        """Give the absent players of *round_* what was chosen for each of
        them before pairing it: a zero-point bye (``zpb``), a definitive
        withdrawal (``withdraw``) or a place in the pairing (``present``)."""
        for player in absent_players:
            match choices.get(player.id):
                case 'zpb':
                    tournament.set_player_byes(player, {round_: Result.ZERO_POINT_BYE})
                case 'withdraw':
                    tournament.set_player_participation(player, withdraw=True)
                case 'present':
                    tournament.check_in_player(player, check_in=True)

    @staticmethod
    def _all_tournaments_row(
        web_context: PairingsAdminWebContext,
        tournament: Tournament,
        load_check_in_data: bool = True,
    ) -> AllTournamentsRow:
        """What can be done to *tournament* along with the other tournaments
        of the event: publish its last round when paired but not published,
        otherwise pair the next one. Without *load_check_in_data*, the
        check-ins the plugins hold are not fetched."""
        client = web_context.client
        system = tournament.pairing_system
        if system.predetermined_pairings:
            return PairingsAdminController._all_tournaments_publish_row(
                web_context, tournament
            )
        if not system.round_per_round_pairing_generation:
            return AllTournamentsRow(
                tournament,
                tournament.current_round,
                reason=_('Its rounds are paired from its own page.'),
            )
        last_round = tournament.current_round
        if last_round == 0:
            return AllTournamentsRow(
                tournament,
                1,
                reason=_('The first round is paired from the page of the tournament.'),
            )
        if last_round > tournament.published_round:
            return PairingsAdminController._all_tournaments_publish_row(
                web_context, tournament, last_round
            )
        round_ = last_round + 1
        if round_ > tournament.rounds:
            return AllTournamentsRow(
                tournament, last_round, reason=_('Every round is paired.')
            )
        permission_handler = system.permission_handler
        reason = None
        if not client.can_use_pairing_engine(tournament.id):
            reason = _('You are not allowed to generate the pairings.')
        elif (manual_round := tournament.manual_pairing_round) is not None:
            reason = _('Validate the pairings of round {round} first.').format(
                round=manual_round
            )
        elif tournament.round_starts_period(round_):
            reason = _(
                'Round {round} starts a new period: pair it from the '
                'page of the tournament, which asks for the ratings to be '
                'checked first.'
            ).format(round=round_)
        elif message := tournament.pairings_generation_disabled_message(round_):
            reason = message
        elif PairingAction.FULL_PAIRING not in permission_handler.allowed_actions(
            RoundStatus.from_round(round_, last_round),
            WarningLevel.NONE,
            tournament.fide_mode,
        ):
            reason = _(
                'Round {round} cannot be paired without a confirmation: pair '
                'it from the page of the tournament.'
            ).format(round=round_)
        if reason:
            return AllTournamentsRow(tournament, round_, reason=reason)
        if load_check_in_data:
            plugin_manager.hook_for_event(
                tournament.event, 'load_tournament_check_in_data'
            )(tournament=tournament)
        absent_players = sorted(
            (
                player
                for player in tournament.get_unpaired_tournament_players(
                    tournament.get_round_boards(round_)
                )
                if player.check_in_status_for_round(round_) == CheckInStatus.ABSENT
            ),
            key=attrgetter('name_sort_key'),
        )
        if absent_players and not client.can_set_zero_point_bye(tournament.id):
            return AllTournamentsRow(
                tournament,
                round_,
                reason=_(
                    'You are not allowed to decide what becomes of the absent players.'
                ),
            )
        return AllTournamentsRow(
            tournament,
            round_,
            action=AllTournamentsAction.PAIR,
            absent_players=absent_players,
        )

    @staticmethod
    def _all_tournaments_publish_row(
        web_context: PairingsAdminWebContext,
        tournament: Tournament,
        round_: int | None = None,
    ) -> AllTournamentsRow:
        """*tournament* with *round_* to publish, by default the round after
        the last one published, all its rounds being paired at once."""
        if round_ is None:
            if not tournament.has_pairings:
                return AllTournamentsRow(
                    tournament,
                    1,
                    reason=_(
                        'The first round is paired from the page of the tournament.'
                    ),
                )
            round_ = tournament.published_round + 1
            if round_ > tournament.rounds:
                return AllTournamentsRow(
                    tournament,
                    tournament.rounds,
                    reason=_('Every round is published.'),
                )
        reason = None
        if not web_context.client.can_publish_pairings(tournament.id):
            reason = _('You are not allowed to publish the pairings.')
        elif (unfinished := tournament.unfinished_round_before(round_)) is not None:
            reason = _('Round {round} is not finished.').format(round=unfinished)
        elif not tournament.can_publish_round(round_):
            reason = _('The pairings of round {round} cannot be published.').format(
                round=round_
            )
        return AllTournamentsRow(
            tournament,
            round_,
            action=None if reason else AllTournamentsAction.PUBLISH,
            reason=reason,
        )

    @classmethod
    def _all_tournaments_rows(
        cls, web_context: PairingsAdminWebContext, load_check_in_data: bool = True
    ) -> list[AllTournamentsRow]:
        unselected_ids = SessionPairingsAllUnselectedTournaments(
            web_context.request, web_context.get_admin_event()
        ).get()
        rows = [
            cls._all_tournaments_row(web_context, tournament, load_check_in_data)
            for tournament in web_context.allowed_tournaments
        ]
        for row in rows:
            row.selected = (
                row.action is not None
                and row.tournament.id not in unselected_ids
                and not row.over_half_absent
            )
        return rows

    @get(
        path='/pairings/all-modal/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-all-modal',
    )
    async def htmx_pairings_all_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'pairing-all',
                'all_tournaments_rows': self._all_tournaments_rows(web_context),
            },
        )

    @get(
        path='/pairings/all-button/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-all-button',
    )
    async def htmx_pairings_all_button(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        """The All tournaments button, with the number of tournaments ready
        to be paired or published."""
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        ready = sum(
            row.action is not None
            for row in self._all_tournaments_rows(web_context, load_check_in_data=False)
        )
        return HTMXTemplate(
            template_name='/admin/pairings/all_tournaments_button.html',
            context=web_context.template_context | {'all_tournaments_ready': ready},
        )

    @post(
        path='/pairings/all/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='pairings-all',
    )
    async def htmx_pairings_all(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        """Pair, pair and publish, or publish the tournaments ticked in the
        modal, one after the other, each as its own Pair or Publish button
        would; a tournament that fails does not stop the others."""
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        event = web_context.get_admin_event()
        rows = self._all_tournaments_rows(web_context)
        selected_ids = {
            row.tournament.id
            for row in rows
            if data.get(f'tournament_{row.tournament.id}')
        }
        SessionPairingsAllUnselectedTournaments(request, event).set(
            [
                row.tournament.id
                for row in rows
                if row.action is not None and row.tournament.id not in selected_ids
            ]
        )
        mode = data.get('mode')
        if mode in ('pair', 'pair_publish'):
            SessionPairingsPairAndPublish(request, event).set(mode == 'pair_publish')
        # Pairing and publishing publishes the rounds ticked to be published
        # too, so that one action brings every tournament to its next round.
        actions = {
            'pair': {AllTournamentsAction.PAIR},
            'pair_publish': {AllTournamentsAction.PAIR, AllTournamentsAction.PUBLISH},
            'publish': {AllTournamentsAction.PUBLISH},
        }.get(mode or '', set())
        publish = mode in ('publish', 'pair_publish')
        page_round = round
        paired, paired_and_published, published = 0, 0, 0
        notes: list[str] = []
        failures: list[dict[str, Any]] = []
        for row in rows:
            if row.action not in actions or row.tournament.id not in selected_ids:
                continue
            if row.action == AllTournamentsAction.PAIR:
                error, round_published, row_notes = await self._pair_for_all(
                    web_context, row, data, publish=publish
                )
                notes.extend(row_notes)
                if error is not None:
                    failures.append(
                        {
                            'tournament': row.tournament,
                            'round': row.round,
                            'error': error,
                        }
                    )
                    continue
                if round_published:
                    paired_and_published += 1
                else:
                    paired += 1
            else:
                row.tournament.set_published_round(row.round)
                published += 1
            if row.tournament.id == tournament_id:
                # The page moves on to the round just paired or published,
                # which it shows again once the modal is closed.
                page_round = row.round
        if not (paired or paired_and_published or published or failures):
            Message.warning(request, _('No tournament was selected.'))
            return self._admin_event_pairings_render(
                PairingsAdminWebContext(request, tournament_id, round)
            )
        done = [
            line
            for count, line in (
                (
                    paired,
                    ngettext(
                        '%(num)d tournament paired.',
                        '%(num)d tournaments paired.',
                        paired,
                    )
                    % {'num': paired},
                ),
                (
                    paired_and_published,
                    ngettext(
                        '%(num)d tournament paired and published.',
                        '%(num)d tournaments paired and published.',
                        paired_and_published,
                    )
                    % {'num': paired_and_published},
                ),
                (
                    published,
                    ngettext(
                        '%(num)d tournament published.',
                        '%(num)d tournaments published.',
                        published,
                    )
                    % {'num': published},
                ),
            )
            if count
        ]
        web_context = PairingsAdminWebContext(
            request, tournament_id, page_round, reload_event=True
        )
        SessionPairingsSelectedRound(
            request, web_context.get_admin_tournament()
        ).set_shown(page_round)
        # The modal comes back on what is left to do, and the page behind it
        # is refreshed once it is closed.
        response = self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'pairing-all',
                'all_tournaments_rows': self._all_tournaments_rows(web_context),
                'all_tournaments_done': done,
                'all_tournaments_notes': notes,
                'all_tournaments_failures': failures,
                'all_tournaments_refresh': True,
            },
        )
        response.headers['HX-Replace-Url'] = request.app.route_reverse(
            'admin-event-pairings-tab',
            event_uniq_id=event.uniq_id,
            tournament_id=tournament_id,
            round=page_round,
        )
        return response

    async def _pair_for_all(
        self,
        web_context: PairingsAdminWebContext,
        row: AllTournamentsRow,
        data: dict[str, str],
        publish: bool,
    ) -> tuple[str | None, bool, list[str]]:
        """Pair the round of *row*, the absent players set aside as chosen in
        the modal, and publish it if asked. Tells why the round could not be
        paired, whether it was published, and the notes to read about it."""
        request = web_context.request
        client = web_context.client
        tournament = row.tournament
        round_ = row.round
        prefix = f't{tournament.id}_'
        choices: dict[int, str | None]
        if row.over_half_absent:
            choice = 'present' if data.get(f'{prefix}over_50') == 'present' else 'zpb'
            choices = {player.id: choice for player in row.absent_players}
        else:
            choices = {
                player.id: data.get(f'{prefix}player_{player.id}')
                for player in row.absent_players
            }
        self._set_absent_players_aside(tournament, round_, row.absent_players, choices)
        tournament.set_valid_pairing_settings()
        async with pairing_engine_run(tournament) as stored_tournament:
            await SnapshotScheduler.snapshot_before_async(
                tournament.event.uniq_id,
                SnapshotReason.BEFORE_PAIRING,
                round_,
                tournament.id,
            )
            try:
                error = await asyncio.to_thread(
                    stored_tournament.generate_round_pairings, round_
                )
            except SharlyChessException as exception:
                error = str(exception)
        if error:
            return error, False, []
        # The tournament holds its event weakly: the event is kept here.
        event = EventLoader.get(request).load_event(tournament.event.uniq_id)
        tournament = event.tournaments_by_id[tournament.id]
        round_published = (
            publish
            and client.can_publish_pairings(tournament.id)
            and tournament.can_publish_round(round_)
        )
        if round_published:
            tournament.set_published_round(round_)
        notes: list[str] = []
        if adjourned_boards := tournament.adjourned_boards(before_round=round_):
            heading, *games = self._adjourned_games_messages(round_, adjourned_boards)
            notes = [f'{tournament.name}: {heading}', *games]
        return None, round_published, notes

    # -------------------------------------------------------------------------
    # Prohibited pairings
    # -------------------------------------------------------------------------

    @staticmethod
    def _prohibited_pairings_fixed(tournament: Tournament) -> bool:
        """Whether the prohibited pairings can no longer change: in FIDE mode,
        they are announced before the first round (FIDE C.05 5.2)."""
        return tournament.fide_mode and tournament.has_pairings

    @classmethod
    def _render_prohibited_pairings_modal(
        cls,
        web_context: PairingsAdminWebContext,
        show_manual_form: bool = False,
        manual_form_index: int | None = None,
        data: dict[str, str] | None = None,
        errors: dict[str, str] | None = None,
        left_fide_mode: bool = False,
    ) -> Template:
        tournament = web_context.get_admin_tournament()
        round_ = web_context.admin_round
        is_team = tournament.is_team_tournament
        locked = tournament.round_has_pairings(round_)
        fide_locked = not locked and cls._prohibited_pairings_fixed(tournament)

        members: list[Any]
        if is_team:
            members = sorted(tournament.teams, key=lambda m: m.name.lower())
            member_options = {str(m.id): m.name for m in members}

            def member_name(member_id: int) -> str:
                member = tournament.teams_by_id.get(member_id)
                return member.name if member else f'#{member_id}'
        else:
            members = sorted(
                tournament.tournament_players, key=lambda m: m.last_name.lower()
            )
            member_options = {str(m.id): m.full_name for m in members}

            def member_name(member_id: int) -> str:
                member = tournament.tournament_players_by_id.get(member_id)
                return member.full_name if member else f'#{member_id}'

        def display(
            groups: list[tuple[ProhibitedPairingConstraint, list[int]]],
        ) -> list[dict]:
            return [
                {
                    'constraint': constraint,
                    'members': [member_name(mid) for mid in member_ids],
                    'count': len(member_ids),
                }
                for constraint, member_ids in groups
            ]

        dimension_options = {'': '-'}
        for dimension in tournament.pairing_dimensions():
            dimension_options[dimension.id] = dimension.label

        manual_groups = [
            {
                'index': index,
                'constraint': ProhibitedPairingConstraint(group.constraint),
                'members': [member_name(mid) for mid in group.member_ids],
            }
            for index, group in enumerate(
                tournament.prohibited_pairings.manual_groups()
            )
        ]

        # The snapshot stores the configured hard + soft groups that were
        # the basis for this round's pairing, so they display directly as
        # groups. ``protect_rank`` (set when soft groups were relaxed) lets
        # us also regenerate the effective groups actually enforced.
        snapshot = tournament.prohibited_pairings.snapshot(round_)
        snapshot_groups = display(
            [
                (ProhibitedPairingConstraint(group.constraint), list(group.member_ids))
                for group in snapshot
            ]
        )
        # Only surface the relaxation detail when a soft separation was
        # actually released. A round that could protect everyone still
        # stores protect_rank at the bottom rank (full protection) — that
        # is not a relaxation and must not be announced as one.
        pp_protect_rank = (
            next(
                (
                    group.protect_rank
                    for group in snapshot
                    if group.protect_rank is not None
                ),
                None,
            )
            if tournament.prohibited_pairings.was_relaxed(round_)
            else None
        )
        pp_released = [
            member_name(mid)
            for mid in tournament.prohibited_pairings.released_members(round_)
        ]

        template_context = {
            'modal': 'prohibited-pairings',
            'pp_round': round_,
            'pp_locked': locked,
            'pp_fide_locked': fide_locked,
            'pp_left_fide_mode': left_fide_mode,
            'pp_is_team': is_team,
            'pp_dimension_options': dimension_options,
            'pp_dimension': tournament.prohibited_pairings.dimension_id or '',
            'pp_dimension_constraint': (
                tournament.prohibited_pairings.dimension_constraint.value
            ),
            'pp_constraint_options': {
                constraint.value: SelectOption(
                    name=str(constraint), tooltip=constraint.description
                )
                for constraint in ProhibitedPairingConstraint
            },
            'pp_manual_constraint_options': {
                constraint.value: SelectOption(
                    name=str(constraint), tooltip=constraint.description
                )
                for constraint in ProhibitedPairingConstraint
                if constraint != ProhibitedPairingConstraint.NONE
            },
            'pp_forced_by_rule_set': (
                tournament.prohibited_pairings.forced_by_rule_set is not None
            ),
            'pp_rule_set_name': tournament.rule_set.name if tournament.rule_set else '',
            'pp_auto_groups': [
                {
                    'label': key,
                    'members': [member_name(mid) for mid in member_ids],
                    'count': len(member_ids),
                }
                for key, member_ids in (
                    tournament.prohibited_pairings.dimension_buckets()
                )
            ],
            'pp_manual_groups': manual_groups,
            # Rule-set / results-based groups for this round (read-only).
            # Once the round is paired they are part of the frozen snapshot,
            # so only surface them while still configurable.
            'pp_rule_groups': []
            if locked
            else [
                {
                    'label': group.name,
                    'constraint': group.constraint,
                    'members': [member_name(mid) for mid in group.member_ids],
                    'count': len(group.member_ids),
                }
                for group in tournament.prohibited_pairings.round_rule_groups(round_)
            ],
            'pp_member_options': member_options,
            'pp_snapshot_groups': snapshot_groups,
            'pp_protect_rank': pp_protect_rank,
            'pp_released': pp_released,
            'pp_show_manual_form': show_manual_form,
            'pp_manual_form_index': manual_form_index,
            'data': data or {},
            'errors': errors or {},
        }
        return cls._admin_event_pairings_render(web_context, template_context)

    @staticmethod
    def _manual_groups_as_tuples(
        tournament: Tournament,
    ) -> list[tuple[ProhibitedPairingConstraint, list[int]]]:
        return [
            (ProhibitedPairingConstraint(group.constraint), list(group.member_ids))
            for group in tournament.prohibited_pairings.manual_groups()
        ]

    @get(
        path='/pairings/prohibited/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-prohibited-pairings-modal',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_admin_prohibited_pairings_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        return self._render_prohibited_pairings_modal(web_context)

    @patch(
        path='/pairings/prohibited/config/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-prohibited-pairings-config',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_admin_prohibited_pairings_config(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        prohibited_pairings = tournament.prohibited_pairings
        if not tournament.round_has_pairings(
            round
        ) and not self._prohibited_pairings_fixed(tournament):
            stored_tournament = tournament.stored_tournament
            dimension = stored_tournament.prohibited_pairing_dimension
            constraint = ProhibitedPairingConstraint(
                stored_tournament.prohibited_pairing_dimension_constraint
            )
            if prohibited_pairings.forced_by_rule_set is None:
                dimension = WebContext.form_data_to_str(data, 'dimension') or None
                raw_constraint = WebContext.form_data_to_str(data, 'constraint') or ''
                if raw_constraint in ProhibitedPairingConstraint:
                    constraint = ProhibitedPairingConstraint(raw_constraint)
            with EventDatabase(tournament.event.uniq_id, True) as database:
                prohibited_pairings.set_config(dimension, constraint, database)
        return self._render_prohibited_pairings_modal(web_context)

    @get(
        path='/pairings/prohibited/manual-form/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-prohibited-pairings-manual-form',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_admin_prohibited_pairings_manual_form(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        index: FromQuery[int] = -1,
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        data: dict[str, str] = {}
        manual_index: int | None = None
        if index >= 0:
            groups = tournament.prohibited_pairings.manual_groups()
            if index < len(groups):
                manual_index = index
                group = groups[index]
                data = {
                    'member_ids': ','.join(str(mid) for mid in group.member_ids),
                    'group_constraint': group.constraint,
                }
        return self._render_prohibited_pairings_modal(
            web_context,
            show_manual_form=True,
            manual_form_index=manual_index,
            data=data,
        )

    @post(
        path='/pairings/prohibited/manual-save/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-prohibited-pairings-manual-save',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_admin_prohibited_pairings_manual_save(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        data: Annotated[
            dict[str, str], Body(media_type=RequestEncodingType.URL_ENCODED)
        ],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        if tournament.round_has_pairings(round) or self._prohibited_pairings_fixed(
            tournament
        ):
            return self._render_prohibited_pairings_modal(web_context)
        raw_ids = WebContext.form_data_to_str(data, 'member_ids') or ''
        member_ids = [int(part) for part in raw_ids.split(',') if part.strip()]
        raw_constraint = WebContext.form_data_to_str(data, 'group_constraint') or ''
        constraint = (
            ProhibitedPairingConstraint(raw_constraint)
            if raw_constraint in ProhibitedPairingConstraint
            and raw_constraint != ProhibitedPairingConstraint.NONE
            else ProhibitedPairingConstraint.HARD
        )
        raw_index = WebContext.form_data_to_str(data, 'index') or ''
        errors: dict[str, str] = {}
        if len(member_ids) < 2:
            errors['member_ids'] = _('Select at least two members.')
        if errors:
            return self._render_prohibited_pairings_modal(
                web_context,
                show_manual_form=True,
                manual_form_index=int(raw_index) if raw_index else None,
                data=data,
                errors=errors,
            )
        groups = self._manual_groups_as_tuples(tournament)
        if raw_index:
            index = int(raw_index)
            if 0 <= index < len(groups):
                groups[index] = (constraint, member_ids)
        else:
            groups.append((constraint, member_ids))
        with EventDatabase(tournament.event.uniq_id, True) as database:
            tournament.prohibited_pairings.set_manual_groups(groups, database)
        return self._render_prohibited_pairings_modal(web_context)

    @delete(
        path='/pairings/prohibited/manual/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}/{index:int}',
        name='admin-prohibited-pairings-manual-delete',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_prohibited_pairings_manual_delete(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        index: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        if not tournament.round_has_pairings(
            round
        ) and not self._prohibited_pairings_fixed(tournament):
            groups = self._manual_groups_as_tuples(tournament)
            if 0 <= index < len(groups):
                del groups[index]
                with EventDatabase(tournament.event.uniq_id, True) as database:
                    tournament.prohibited_pairings.set_manual_groups(groups, database)
        return self._render_prohibited_pairings_modal(web_context)

    @get(
        path='/pairings/fide-log-modal/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-fide-log-modal',
    )
    async def htmx_admin_pairings_fide_log_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        return self._admin_event_pairings_render(web_context, {'modal': 'fide-log'})

    @post(
        path='/pairings/prohibited/leave-fide-mode/'
        '{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-prohibited-pairings-leave-fide-mode',
        guards=[TournamentActionGuard(AuthAction.USE_PAIRING_ENGINE)],
    )
    async def htmx_admin_prohibited_pairings_leave_fide_mode(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        """Leave FIDE mode to change the prohibited pairings once the
        tournament has started, the double warning having been confirmed."""
        web_context = PairingsAdminWebContext(request, tournament_id, round)
        tournament = web_context.get_admin_tournament()
        if not self._prohibited_pairings_fixed(tournament):
            return self._render_prohibited_pairings_modal(web_context)
        tournament.leave_fide_mode()
        Message.warning(
            request,
            _('Tournament [{tournament}] has left FIDE mode.').format(
                tournament=tournament.name
            ),
        )
        return self._render_prohibited_pairings_modal(web_context, left_fide_mode=True)

    @put(
        path='/tournament/add-illegal-move/{event_uniq_id:str}/{tournament_id:int}/{round:int}/{player_id:int}',
        name='admin-tournament-add-illegal-move',
        guards=[TournamentActionGuard(AuthAction.SET_ILLEGAL_MOVES)],
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_tournament_add_illegal_move(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
        tournament_id: FromPath[int],
        round: FromPath[int],
        player_id: FromPath[int],
        board_id: FromQuery[int | None] = None,
    ) -> Template:
        web_context: PairingsAdminWebContext = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            player_id=player_id,
            round_=round,
            board_id=board_id,
        )
        tournament = web_context.get_admin_tournament()
        tournament_player = web_context.get_admin_player()
        if tournament.store_illegal_move(tournament_player):
            self.publish_illegal_moves(channels, tournament, tournament_player)
        if board_id is None:
            return self._admin_event_pairings_render(web_context=web_context)
        # Called from the board modal, which stays open for the next tap: the
        # modal has to be part of the answer or the swap closes it, and it has
        # to be built from a context read back after the change or it shows
        # the count as it was.
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            board_id=board_id,
            reload_event=True,
        )
        return self._admin_event_pairings_render(
            web_context=web_context,
            template_context={
                'modal': 'pairing',
                'board': web_context.admin_board,
                'illegal_moves_changed': True,
            },
        )

    @delete(
        path='/tournament/delete-illegal-move/{event_uniq_id:str}/{tournament_id:int}/{round:int}/{player_id:int}',
        name='admin-tournament-delete-illegal-move',
        guards=[TournamentActionGuard(AuthAction.SET_ILLEGAL_MOVES)],
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_tournament_delete_illegal_move(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
        tournament_id: FromPath[int],
        round: FromPath[int],
        player_id: FromPath[int],
        board_id: FromQuery[int | None] = None,
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            player_id=player_id,
            round_=round,
            board_id=board_id,
        )
        tournament = web_context.get_admin_tournament()
        tournament_player = web_context.get_admin_player()
        if tournament.delete_illegal_move(tournament_player):
            self.publish_illegal_moves(channels, tournament, tournament_player)
        if board_id is None:
            return self._admin_event_pairings_render(web_context=web_context)
        # Called from the board modal, which stays open for the next tap: the
        # modal has to be part of the answer or the swap closes it, and it has
        # to be built from a context read back after the change or it shows
        # the count as it was.
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
            board_id=board_id,
            reload_event=True,
        )
        return self._admin_event_pairings_render(
            web_context=web_context,
            template_context={
                'modal': 'pairing',
                'board': web_context.admin_board,
                'illegal_moves_changed': True,
            },
        )

    @put(
        path='/pairing/rating-correction/{event_uniq_id:str}/{tournament_id:int}'
        '/{round:int}/{board_id:int}/{white_player_id:int}/{result:int}',
        name='admin-pairings-set-rating-correction',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
    )
    async def htmx_admin_set_rating_correction(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        board_id: FromPath[int],
        white_player_id: FromPath[int],
        result: FromPath[int],
    ) -> Template:
        web_context = self._rating_correction_context(
            request, tournament_id, round, board_id
        )
        board = web_context.get_admin_board()
        if white_player_id not in (board.white_player_id, board.black_player_id):
            raise ClientException(
                f'Player [{white_player_id}] is not on board [{board_id}].'
            )
        if Result(result) not in RATING_CORRECTION_RESULTS:
            raise ClientException(f'Result [{result}] cannot correct a game.')
        web_context.get_admin_tournament().correct_for_rating(
            board, white_player_id, Result(result)
        )
        return self._render_rating_correction(request, tournament_id, round, board_id)

    @delete(
        path='/pairing/rating-correction/{event_uniq_id:str}/{tournament_id:int}'
        '/{round:int}/{board_id:int}',
        name='admin-pairings-delete-rating-correction',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
        status_code=HTTP_200_OK,
    )
    async def htmx_admin_delete_rating_correction(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
        board_id: FromPath[int],
    ) -> Template:
        web_context = self._rating_correction_context(
            request, tournament_id, round, board_id
        )
        web_context.get_admin_tournament().remove_rating_correction(
            web_context.get_admin_board()
        )
        return self._render_rating_correction(request, tournament_id, round, board_id)

    @staticmethod
    def _rating_correction_context(
        request: HTMXRequest, tournament_id: int, round_: int, board_id: int
    ) -> PairingsAdminWebContext:
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, round_=round_, board_id=board_id
        )
        if not web_context.corrects_for_rating:
            raise ClientException(
                f'The games of round [{round_}] cannot be corrected for the '
                'rating report.'
            )
        board = web_context.get_admin_board()
        if board.white_player_id is None or board.black_player_id is None:
            raise ClientException(f'Board [{board_id}] is not a game.')
        return web_context

    def _render_rating_correction(
        self, request: HTMXRequest, tournament_id: int, round_: int, board_id: int
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round_,
            board_id=board_id,
            reload_event=True,
        )
        return self._admin_event_pairings_render(
            web_context=web_context,
            template_context={'modal': 'pairing', 'board': web_context.admin_board},
        )

    @get(
        path='/pairings/needs-refresh-message/{event_uniq_id:str}/{tournament_id:int}/{round:int}/{reason:str}',
        name='pairings-needs-refresh-message',
    )
    async def htmx_pairings_refresh_message(
        self,
        request: HTMXRequest,
        event_uniq_id: FromPath[str],
        tournament_id: FromPath[int],
        round: FromPath[int],
        reason: FromPath[str],
        ignore: FromQuery[bool] = False,
    ) -> Template:
        if ignore:
            return HTMXTemplate(template_name='/common/empty.html')
        return HTMXTemplate(
            template_name='/admin/common/needs_refresh.html',
            context={
                'url': request.app.route_reverse(
                    'admin-event-pairings-tab',
                    event_uniq_id=event_uniq_id,
                    tournament_id=tournament_id,
                    round=round,
                ),
                'reason': reason,
            },
        )

    @get(
        path=(
            '/pairings/absents-modal/new-check-ins-message/'
            '{event_uniq_id:str}/{tournament_id:int}/{round:int}'
        ),
        name='absents-modal-new-check-ins-message',
    )
    async def htmx_absents_modal_new_check_ins_message(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
        )
        return HTMXTemplate(
            template_name='/admin/pairings/absents_new_check_ins_alert.html',
            context=web_context.template_context,
        )

    @classmethod
    def publish_new_user_results(
        cls,
        channels: ChannelsPlugin,
        event_uniq_id: str,
        tournament_id: int,
        round_: int,
        boards: Iterable[Board],
    ) -> None:
        """Tell the pages that the results of these boards changed, naming
        the boards and their players."""
        boards = list(boards)
        data = {
            'detail': {
                'board_ids': sorted(board.id for board in boards),
                'player_ids': sorted(
                    player_id
                    for board in boards
                    for player_id in (board.white_player_id, board.black_player_id)
                    if player_id is not None
                ),
            }
        }
        mark_tournament_change_announced(event_uniq_id, tournament_id)
        channels.publish(
            {
                'event': f'new-user-results|{event_uniq_id}|{tournament_id}|{round_}',
                'data': data,
            },
            [event_channel(event_uniq_id)],
        )
        channels.publish(
            {
                'event': f'new-user-results|{event_uniq_id}',
                'data': data,
            },
            [event_channel(event_uniq_id)],
        )

    @classmethod
    def publish_illegal_moves(
        cls,
        channels: ChannelsPlugin,
        tournament: Tournament,
        tournament_player: TournamentPlayer,
    ) -> None:
        """Tell the pages that the illegal moves of a player changed, as a
        change to their board in the current round."""
        board = tournament_player.pairings[tournament.current_round].board
        cls.publish_new_user_results(
            channels,
            tournament.event.uniq_id,
            tournament.id,
            tournament.current_round,
            [board] if board is not None else [],
        )

    @get(
        path='/pairings/info-modal/{event_uniq_id:str}/{tournament_id:int}/{round:int}',
        name='admin-pairings-info-modal',
    )
    async def admin_pairings_info_modal(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        round: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(
            request,
            tournament_id=tournament_id,
            round_=round,
        )
        tournament = web_context.get_admin_tournament()

        if tournament.event.is_team_event:
            return self._team_pairings_info_modal(web_context, tournament, round)

        engine = tournament.pairing_variation.engine
        if not isinstance(engine, BbpPairings):
            # The system offers no information button; a page that still
            # carries one is out of date, so answer with a fresh one.
            return self._admin_event_pairings_render(web_context)

        warning: str | None = None
        (history, boards) = engine.get_history(tournament=tournament, round_=round)
        if tournament.round_has_pairings(round) and engine.pairings_diff(
            tournament, round, ignore_order=False, expected_stored_boards=boards
        ):
            warning = _(
                'Current pairings differ from the expected Swiss pairings, '
                'possibly due to manual changes, complementary pairings, '
                'or renumbering after rating/late-entry adjustments.'
            )

        buckets: dict[float, list[TournamentHistoryPlayer]] = defaultdict(list)

        # Put each player in the right bucket
        for player in history.players:
            buckets[player.points].append(player)

        # Sort players within each bucket by player id
        for players in buckets.values():
            players.sort(key=lambda p: p.id)

        # Create grouped list
        grouped = list(buckets.items())

        # Sort groups by points (highest first)
        grouped.sort(key=lambda it: it[0], reverse=True)

        return self._admin_event_pairings_render(
            web_context,
            {
                'modal': 'pairing_info',
                'pairing_history': grouped,
                'players_by_pairing_number': tournament.tournament_players_by_pairing_number,
                'warning': warning,
            },
        )

    @classmethod
    def _team_pairing_checklist(
        cls, tournament: Tournament, round_: int
    ) -> TeamTournamentHistory | None:
        """The engine's checklist for *round_*, or ``None`` when it can't
        supply one — the round-robin team engines pair from a fixed table
        and never run bbpPairings, and a round that cannot be paired has
        no checklist to show."""
        engine = tournament.pairing_variation.engine
        if not isinstance(engine, TeamSwissEngine):
            return None
        try:
            return engine.get_team_history(tournament, round_)
        except SharlyChessException as exception:
            logger.warning(
                'Could not read the team pairing checklist for round %s: %s',
                round_,
                exception,
            )
            return None

    @classmethod
    def _team_pairings_info_modal(
        cls,
        web_context: PairingsAdminWebContext,
        tournament: Tournament,
        round: int,
    ) -> Template:
        """Team-mode counterpart to the individual info modal: per-team
        rows with TPN, name, accumulated MP/GP at the start of *round*,
        and the chronological list of opponents up to *round - 1* (each
        rendered as the opposing team's TPN, with a tooltip carrying
        the team name)."""
        opponents_by_team: dict[int, list[int | None]] = {
            team.id: [] for team in tournament.teams
        }
        # Per-team colour history on board 0 (the team's overall colour
        # in each match). Same length as ``opponents_by_team[id]``.
        colors_by_team: dict[int, list[str | None]] = {
            team.id: [] for team in tournament.teams
        }
        pattern = tournament.color_pattern or ''
        team_a_board0_color = pattern[0].upper() if pattern else 'W'
        team_b_board0_color = 'B' if team_a_board0_color == 'W' else 'W'
        for r in range(1, round):
            paired_team_ids: set[int] = set()
            for tb in tournament.get_round_team_boards(r):
                stb = tb.stored_team_board
                if stb.team_b_id is None:
                    opponents_by_team.setdefault(stb.team_a_id, []).append(None)
                    colors_by_team.setdefault(stb.team_a_id, []).append(None)
                    paired_team_ids.add(stb.team_a_id)
                    continue
                opponents_by_team.setdefault(stb.team_a_id, []).append(stb.team_b_id)
                opponents_by_team.setdefault(stb.team_b_id, []).append(stb.team_a_id)
                colors_by_team.setdefault(stb.team_a_id, []).append(team_a_board0_color)
                colors_by_team.setdefault(stb.team_b_id, []).append(team_b_board0_color)
                paired_team_ids.add(stb.team_a_id)
                paired_team_ids.add(stb.team_b_id)
            for tid, hist in opponents_by_team.items():
                if tid not in paired_team_ids:
                    hist.append(None)
                    colors_by_team.setdefault(tid, []).append(None)
        teams_by_id = tournament.event.teams_by_id
        rows: list[dict[str, Any]] = []
        # Prefer the engine's own checklist: it is what the pairing was
        # actually decided on, so nothing shown here can drift from it.
        # Only the team-Swiss engine goes through bbpPairings; the
        # round-robin ones pair from a fixed table and are reconstructed
        # below.
        history = cls._team_pairing_checklist(tournament, round)
        # Round-robin team engines don't run bbpPairings and never use a
        # secondary score for colours, so the reconstruction below leaves
        # the column hidden too.
        show_secondary = False
        if history is not None:
            team_by_tpn = {
                team.pairing_number: team
                for team in tournament.teams
                if team.pairing_number is not None
            }
            # The engine only reports a secondary score when the
            # tournament uses one for colour allocation (C.04.6 §4.2.2).
            # This modal explains the pairing, so rather than substituting
            # a figure the engine ignored, the column is dropped.
            show_secondary = any(
                entry.secondary_points is not None for entry in history.teams
            )
            for entry in history.teams:
                team = team_by_tpn.get(entry.id)
                if team is None:
                    continue
                opponent = team_by_tpn.get(entry.current_opponent or 0)
                rows.append(
                    {
                        'team': team,
                        'tpn': entry.id,
                        'mp': entry.points,
                        'gp': entry.secondary_points,
                        'rank': None,
                        'opponents': [
                            getattr(team_by_tpn.get(tpn or 0), 'id', None)
                            for tpn in entry.previous_opponents
                        ],
                        'colors': [
                            color.value if color else None
                            for color in entry.color_history
                        ],
                        'preference': entry.color_preference,
                        'eligible_for_bye': entry.eligible_for_bye,
                        'current_opponent': opponent,
                        'current_color': entry.current_color,
                        'has_bye': entry.has_bye,
                    }
                )
        else:
            # Standings as they stand entering this round (the modal shows
            # the accumulated MP/GP "at the start of round").
            for standing in tournament.team_standings(after_round=round - 1):
                team = standing.team
                rows.append(
                    {
                        'team': team,
                        'tpn': team.pairing_number,
                        'mp': tournament.team_primary_score_before_round(
                            team.id, round
                        ),
                        'gp': standing.gp,
                        'rank': standing.rank,
                        'opponents': opponents_by_team.get(team.id, []),
                        'colors': colors_by_team.get(team.id, []),
                        'preference': None,
                        'eligible_for_bye': None,
                        'current_opponent': None,
                        'current_color': None,
                        'has_bye': False,
                    }
                )
        buckets: dict[float, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            buckets[row['mp']].append(row)
        for entries in buckets.values():
            entries.sort(key=lambda r: (r['tpn'] or 0, r['team'].name.lower()))
        grouped = sorted(buckets.items(), key=lambda it: it[0], reverse=True)
        return cls._admin_event_pairings_render(
            web_context,
            {
                'modal': 'team_pairing_info',
                'team_info_groups': grouped,
                'show_secondary': show_secondary,
                'primary_is_game_points': (
                    tournament.primary_score == ScoreType.GAME_POINTS
                ),
                'teams_by_id': teams_by_id,
                'history_columns': max((len(r['opponents']) for r in rows), default=0),
            },
        )

    @patch(
        path='/manual-tiebreak/update/{event_uniq_id:str}/{tournament_id:int}',
        name='admin-manual-tiebreak-update',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
    )
    async def htmx_admin_manual_tiebreak_update(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        data: Annotated[
            dict[str, str | list[int]],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id=tournament_id)

        tournament = web_context.get_admin_tournament()
        # The groups below are read from the standings: compute them here
        # rather than rely on a page that showed them before.
        tournament.compute_tournament_player_ranks()

        player_data = data['player']
        ordered_player_ids: list[int] = (
            player_data if isinstance(player_data, list) else []
        )

        # Group players by manual_rank_key, preserving current order
        by_rank: dict[object, list[TournamentPlayer]] = defaultdict(list)
        for tournament_player in sorted(
            tournament.tournament_players, key=attrgetter('rank'), reverse=True
        ):
            by_rank[tournament_player.before_manual_rank_key].append(tournament_player)

        players_to_update: dict[int, int | None] = {}

        #  Update manual_tiebreaks: assign only to point groups whose index varies from the natural sort order, clear for others
        for group in by_rank.values():
            # Singletons never need manual tiebreak
            if len(group) <= 1:
                for tournament_player in group:
                    if tournament_player.manual_tiebreak is not None:
                        players_to_update[tournament_player.id] = None
                continue

            # Current order (by manual_rank_key) and submitted order (restricted to this group)
            current_group_ids = [tournament_player.id for tournament_player in group][
                ::-1
            ]

            new_group_ids = [
                pid for pid in ordered_player_ids if pid in current_group_ids
            ]
            # Ignore groups that have not been modified
            if current_group_ids == new_group_ids:
                continue

            # Maps of index within the group
            for index, player_id in enumerate(new_group_ids):
                players_to_update[player_id] = len(group) - index

        if players_to_update:
            with EventDatabase(tournament.event.uniq_id, True) as database:
                database.set_tournament_players_manual_tiebreak(
                    tournament_id, players_to_update
                )
                tournament.record(
                    JournalAction.MANUAL_TIE_BREAKS_SET,
                    tournament.current_round or None,
                    data={
                        'players': [
                            tournament.tournament_players_by_id[player_id].full_name
                            for player_id, value in players_to_update.items()
                            if value is not None
                        ]
                    },
                )

        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, reload_event=True
        )

        # Re-render the admin pairings view
        return self._admin_event_pairings_render(web_context)

    @post(
        path='/manual-tiebreak/reset/{event_uniq_id:str}/{tournament_id:int}',
        name='admin-manual-tiebreak-reset',
        guards=[TournamentActionGuard(AuthAction.UPDATE_RESULTS)],
    )
    async def htmx_admin_manual_tiebreak_reset(
        self,
        request: HTMXRequest,
        event_uniq_id: FromPath[str],
        tournament_id: FromPath[int],
    ) -> Template:
        web_context = PairingsAdminWebContext(request, tournament_id=tournament_id)
        tournament = web_context.get_admin_tournament()
        with EventDatabase(event_uniq_id, True) as database:
            tournament.tie_break_configuration.delete_manual_values(database)
            if any(
                player.manual_tiebreak is not None
                for player in tournament.tournament_players
            ):
                tournament.record(
                    JournalAction.MANUAL_TIE_BREAKS_RESET,
                    tournament.current_round or None,
                )
        web_context = PairingsAdminWebContext(
            request, tournament_id=tournament_id, reload_event=True
        )
        return self._admin_event_pairings_render(web_context)
