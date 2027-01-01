import time
from contextlib import suppress
from typing import Any

from litestar import patch, delete, put, get
from litestar.di import NamedDependency
from litestar.plugins.htmx import HTMXRequest, HTMXTemplate
from litestar.response import Template
from litestar.status_codes import HTTP_200_OK
from litestar.channels import ChannelsPlugin
from litestar.exceptions import (
    ClientException,
    NotFoundException,
    PermissionDeniedException,
)

from common.i18n import _
from data.access_levels.actions import AuthAction
from data.board import Board
from data.screens.screen import Screen
from data.teams.extra_game import EXTRA_GAME_RESULTS
from database.sqlite.event.event_database import EventDatabase
from utils.enum import Result
from web.controllers.admin.pairings_admin_controller import PairingsAdminController
from web.controllers.admin.player_admin_controller import PlayerAdminController
from web.controllers.user.base_screen_user_controller import (
    BaseScreenUserController,
    ScreenEntityUserWebContext,
)
from web.guards import (
    EventGuard,
    ViewScreenGuard,
    TournamentActionGuard,
    SetExtraGameResultGuard,
    SetResultGuard,
    ViewDisplayControllerGuard,
)
from web.messages import Message
from web.session import (
    SessionLastResultUpdated,
    LastBoardUpdated,
    LastPlayerUpdated,
    SessionLastIllegalMoveUpdated,
    SessionLastCheckInUpdated,
)
from web.utils import RequestUtils


class UserInputWebContext(ScreenEntityUserWebContext):
    def __init__(self, request: HTMXRequest):
        super().__init__(request)
        self.tournament = RequestUtils.get_tournament(request)
        self.display_controller = RequestUtils.get_optional_display_controller(request)
        if self.display_controller:
            screens = self.display_controller.screens_for(
                self.client.can_view_private_screens
            )
            if not screens:
                raise NotFoundException(
                    f'Display controller [{self.display_controller.id}] shows no screen.'
                )
            try:
                screen_index = int(request.query_params.get('screen_index', 0))
            except ValueError:
                screen_index = 0
            self.rotator_screen_index = screen_index % len(screens)
            self._screen = screens[self.rotator_screen_index]
        else:
            self._screen = RequestUtils.get_screen(request)
            self._follow_menu(request)

    def _follow_menu(self, request: HTMXRequest) -> None:
        """Keeps a page reached through a menu on that menu once the entry is
        done, when the request says which one and the page really is on it."""
        menu_id = request.query_params.get('menu_id', '')
        menu = (
            self.user_event.menus_by_id.get(int(menu_id)) if menu_id.isdigit() else None
        )
        if menu is None:
            return
        indexes = menu.screen_indexes(self.client.can_view_private_screens)
        if self._screen.uniq_id in indexes:
            self.menu = menu
            self.rotator_screen_index = indexes[self._screen.uniq_id]

    @property
    def screen(self) -> Screen:
        return self._screen

    def require_input(self, results: bool) -> None:
        """Refuses an entry the screen does not take: results, or check-ins
        when *results* is False, on a screen accepting input and showing the
        tournament."""
        screen_type = self.screen.screen_type
        takes_it = (
            screen_type.allows_result_input if results else screen_type.allows_check_in
        )
        if not (
            takes_it
            and self.screen.accepts_input
            and screen_type.relates_to_tournament(self.screen, self.tournament)
        ):
            raise PermissionDeniedException(
                f'Screen [{self.screen.uniq_id}] does not take this entry.'
            )

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'tournament': self.tournament,
        }


class ResultUserWebContext(UserInputWebContext):
    def __init__(self, request: HTMXRequest):
        super().__init__(request)
        self.board = RequestUtils.get_board(request)
        self.round = self.board.round
        self.result = RequestUtils.get_result(request)

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'board': self.board,
        }


class ExtraGameUserWebContext(UserInputWebContext):
    def __init__(self, request: HTMXRequest):
        super().__init__(request)
        self.extra_game = RequestUtils.get_extra_game(request)
        self.round = self.extra_game.round
        self.result = RequestUtils.get_result(request)

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'extra_game': self.extra_game,
        }


class PlayerUserWebContext(UserInputWebContext):
    def __init__(self, request: HTMXRequest):
        super().__init__(request)
        self.tournament_player = RequestUtils.get_tournament_player(request)
        self.board: Board | None = (
            self.tournament.boards[self.tournament_player.board_id]
            if self.tournament_player.board_id is not None
            else None
        )

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'tournament_player': self.tournament_player,
            'board': self.board,
        }


class TeamUserWebContext(UserInputWebContext):
    def __init__(self, request: HTMXRequest):
        super().__init__(request)
        self.team = RequestUtils.get_team(request)
        if self.team.id not in self.tournament.teams_by_id:
            raise NotFoundException(
                f'Team [{self.team.id}] not found in tournament [{self.tournament.name}].'
            )

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'team': self.team,
        }


class InputUserController(BaseScreenUserController):
    """Controller containing all the input endpoints accessed from screens.
    All endpoints have to be accessible from either a screen of a display controller."""

    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [  # noqa: RUF012
        EventGuard(),
        ViewScreenGuard(),
        ViewDisplayControllerGuard(),
    ]

    @get(
        path=[
            '/view/checkin-modal/{is_screen:int}/{event_uniq_id:str}/'
            '{screen_uniq_id:str}/{tournament_id:int}/{player_id:int}',
            '/view/checkin-modal/0/{event_uniq_id:str}/'
            '{display_controller_id:int}/{tournament_id:int}/{player_id:int}',
        ],
        name='user-checkin-modal',
    )
    async def htmx_user_checkin_modal(self, request: HTMXRequest) -> Template:
        web_context = PlayerUserWebContext(request)
        web_context.require_input(results=False)
        return HTMXTemplate(
            template_name='user/modals/check_in_modal.html',
            context=web_context.template_context,
            re_target='#modal-wrapper',
            trigger_event='modal_opened',
            after='settle',
        )

    @patch(
        path=[
            '/view/toggle-check-in/{is_screen:int}/{event_uniq_id:str}/'
            '{screen_uniq_id:str}/{tournament_id:int}/{player_id:int}',
            '/view/toggle-check-in/0/{event_uniq_id:str}/'
            '{display_controller_id:int}/{tournament_id:int}/{player_id:int}',
        ],
        name='user-toggle-check-in',
        guards=[TournamentActionGuard(AuthAction.CHECK_IN_PLAYERS)],
    )
    async def htmx_user_toggle_check_in(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
    ) -> Template:
        web_context = PlayerUserWebContext(request)
        web_context.require_input(results=False)
        tournament = web_context.tournament
        player = web_context.tournament_player
        # A check-in sent again, after a wait for the server or from a screen
        # that had not caught up, finds the player already as asked: there is
        # nothing to change.
        shown = RequestUtils.get_shown_value(request)
        if shown is None or bool(shown) == player.check_in:
            tournament.check_in_player(player, not player.check_in)
            PlayerAdminController.publish_new_checkin(channels, tournament, [player.id])
        SessionLastCheckInUpdated(request).set(
            LastPlayerUpdated(
                tournament_id=tournament.id,
                player_id=player.id,
                expiration=time.time() + 20,
            )
        )
        return self._user_screen_render(web_context)

    @get(
        path=[
            '/view/team-checkin-modal/{event_uniq_id:str}/{screen_uniq_id:str}/{tournament_id:int}/{team_id:int}',
            '/view/team-checkin-modal/0/{event_uniq_id:str}/'
            '{display_controller_id:int}/{tournament_id:int}/{team_id:int}',
        ],
        name='user-team-checkin-modal',
    )
    async def htmx_user_team_checkin_modal(self, request: HTMXRequest) -> Template:
        web_context = TeamUserWebContext(request)
        web_context.require_input(results=False)
        return HTMXTemplate(
            template_name='user/modals/team_check_in_modal.html',
            context=web_context.template_context,
            re_target='#modal-wrapper',
            trigger_event='modal_opened',
            after='settle',
        )

    @patch(
        path=[
            '/view/team-toggle-check-in/{event_uniq_id:str}/{screen_uniq_id:str}/{tournament_id:int}/{team_id:int}',
            '/view/team-toggle-check-in/0/{event_uniq_id:str}/'
            '{display_controller_id:int}/{tournament_id:int}/{team_id:int}',
        ],
        name='user-team-toggle-check-in',
        guards=[TournamentActionGuard(AuthAction.CHECK_IN_PLAYERS)],
    )
    async def htmx_user_team_toggle_check_in(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
    ) -> Template:
        web_context = TeamUserWebContext(request)
        web_context.require_input(results=False)
        tournament = web_context.tournament
        team = web_context.team
        # As for a player: a check-in sent again finds the team already as asked.
        shown = RequestUtils.get_shown_value(request)
        if shown is None or bool(shown) == team.check_in:
            with EventDatabase(tournament.event.uniq_id, True) as database:
                team.set_check_in(not team.check_in, database)
            PlayerAdminController.publish_new_checkin(
                channels, tournament, [player.id for player in team.players]
            )
        return self._user_screen_render(web_context)

    def _delete_or_add_illegal_move(
        self, request: HTMXRequest, channels: ChannelsPlugin, add: bool
    ) -> Template:
        web_context = PlayerUserWebContext(request)
        web_context.require_input(results=True)
        tournament = web_context.tournament
        player = web_context.tournament_player
        shown_count = RequestUtils.get_shown_value(request)
        if (
            shown_count is not None
            and shown_count != player.pairings[tournament.current_round].illegal_moves
        ):
            return self._user_screen_render(web_context)
        session_handler = SessionLastIllegalMoveUpdated(request)
        last_player_updated = LastPlayerUpdated(
            tournament_id=tournament.id,
            player_id=player.id,
            expiration=time.time() + 20,
        )
        if add:
            changed = tournament.store_illegal_move(player)
        else:
            changed = tournament.delete_illegal_move(player)
            if not changed:
                Message.error(
                    request,
                    f'Player [{player.id}] has no illegal move recorded.',
                )
        if changed:
            session_handler.set(last_player_updated)
            PairingsAdminController.publish_illegal_moves(channels, tournament, player)
        return self._user_screen_render(web_context)

    @put(
        path=[
            '/view/add-illegal-move/{is_screen:int}/{event_uniq_id:str}/'
            '{screen_uniq_id:str}/{tournament_id:int}/{player_id:int}',
            '/view/add-illegal-move/0/{event_uniq_id:str}/'
            '{display_controller_id:int}/{tournament_id:int}/{player_id:int}',
        ],
        name='user-add-illegal-move',
        guards=[TournamentActionGuard(AuthAction.SET_ILLEGAL_MOVES)],
        status_code=HTTP_200_OK,
    )
    async def htmx_user_add_illegal_move(
        self, request: HTMXRequest, channels: NamedDependency[ChannelsPlugin]
    ) -> Template:
        return self._delete_or_add_illegal_move(request, channels, add=True)

    @delete(
        path=[
            '/view/delete-illegal-move/{is_screen:int}/{event_uniq_id:str}/'
            '{screen_uniq_id:str}/{tournament_id:int}/{player_id:int}',
            '/view/delete-illegal-move/0/{event_uniq_id:str}/'
            '{display_controller_id:int}/{tournament_id:int}/{player_id:int}',
        ],
        name='user-delete-illegal-move',
        guards=[TournamentActionGuard(AuthAction.SET_ILLEGAL_MOVES)],
        status_code=HTTP_200_OK,
    )
    async def htmx_user_delete_illegal_move(
        self, request: HTMXRequest, channels: NamedDependency[ChannelsPlugin]
    ) -> Template:
        return self._delete_or_add_illegal_move(request, channels, add=False)

    @get(
        path=[
            '/view/result-modal/{is_screen:int}/{event_uniq_id:str}/{screen_uniq_id:str}/'
            '{tournament_id:int}/{board_id:int}',
            '/view/result-modal/0/{event_uniq_id:str}/{display_controller_id:int}/'
            '{tournament_id:int}/{board_id:int}',
        ],
        name='user-result-modal',
        guards=[TournamentActionGuard(AuthAction.ENTER_RESULTS)],
    )
    async def htmx_user_result_modal(self, request: HTMXRequest) -> Template:
        web_context = ResultUserWebContext(request)
        web_context.require_input(results=True)
        return HTMXTemplate(
            template_name='user/modals/results_modal.html',
            context=web_context.template_context,
            re_target='#modal-wrapper',
            trigger_event='modal_opened',
            after='settle',
        )

    @put(
        path=[
            '/view/update-result/{is_screen:int}/{event_uniq_id:str}/{screen_uniq_id:str}/'
            '{tournament_id:int}/{round:int}/{board_id:int}/{result:int}',
            '/view/update-result/0/{event_uniq_id:str}/{display_controller_id:int}/'
            '{tournament_id:int}/{round:int}/{board_id:int}/{result:int}',
        ],
        name='user-update-result',
        guards=[SetResultGuard(from_screen=True)],
    )
    async def htmx_user_update_result(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
    ) -> Template:
        web_context = ResultUserWebContext(request)
        web_context.require_input(results=True)
        event = web_context.user_event
        tournament = web_context.tournament
        round_ = web_context.round
        board = web_context.board
        result = web_context.result
        if tournament.awaits_publication(round_):
            raise ClientException(
                f'Round [{round_}] of tournament [{tournament.id}] is not published.'
            )
        shown_result = RequestUtils.get_shown_value(request)
        if shown_result is not None and board.result not in (shown_result, result):
            Message.warning(
                request,
                (
                    _(
                        'The result of board {board} was cleared by someone else '
                        'in the meantime: nothing was recorded.'
                    )
                    if board.no_result
                    else _(
                        'The result of board {board} was changed to {result} by '
                        'someone else in the meantime: nothing was recorded.'
                    )
                ).format(board=board.number_str, result=board.result_str),
            )
            return self._user_screen_render(
                web_context,
                template_name='user/screen/content_update.html',
                trigger_event='close_modal',
            )
        # A result sent again from a screen that had not caught up finds the
        # board already holding it: there is nothing to record.
        if shown_result is None or board.result == shown_result:
            if result == Result.NO_RESULT:
                with suppress(ValueError):
                    tournament.delete_result(board)
            else:
                tournament.add_result(board, result)
            PairingsAdminController.publish_new_user_results(
                channels, event.uniq_id, tournament.id, round_, [board]
            )
        SessionLastResultUpdated(web_context.request).set(
            LastBoardUpdated(
                tournament_id=tournament.id,
                round=round_,
                # DB identifier, not the display id — display ids repeat
                # across team match blocks.
                board_id=board.id,
                expiration=time.time() + 20,
            )
        )
        return self._user_screen_render(
            web_context,
            template_name='user/screen/content_update.html',
            trigger_event='close_modal',
        )

    @get(
        path=[
            '/view/extra-game-result-modal/{is_screen:int}/{event_uniq_id:str}/'
            '{screen_uniq_id:str}/{tournament_id:int}/{team_board_id:int}/'
            '{extra_game_key:str}',
            '/view/extra-game-result-modal/0/{event_uniq_id:str}/'
            '{display_controller_id:int}/{tournament_id:int}/{team_board_id:int}/'
            '{extra_game_key:str}',
        ],
        name='user-extra-game-result-modal',
        guards=[TournamentActionGuard(AuthAction.ENTER_RESULTS)],
    )
    async def htmx_user_extra_game_result_modal(self, request: HTMXRequest) -> Template:
        web_context = ExtraGameUserWebContext(request)
        web_context.require_input(results=True)
        return HTMXTemplate(
            template_name='user/modals/extra_game_results_modal.html',
            context=web_context.template_context,
            re_target='#modal-wrapper',
            trigger_event='modal_opened',
            after='settle',
        )

    @put(
        path=[
            '/view/update-extra-game-result/{is_screen:int}/{event_uniq_id:str}/'
            '{screen_uniq_id:str}/{tournament_id:int}/{team_board_id:int}/'
            '{extra_game_key:str}/{result:int}',
            '/view/update-extra-game-result/0/{event_uniq_id:str}/'
            '{display_controller_id:int}/{tournament_id:int}/{team_board_id:int}/'
            '{extra_game_key:str}/{result:int}',
        ],
        name='user-update-extra-game-result',
        guards=[SetExtraGameResultGuard()],
    )
    async def htmx_user_update_extra_game_result(
        self,
        request: HTMXRequest,
        channels: NamedDependency[ChannelsPlugin],
    ) -> Template:
        web_context = ExtraGameUserWebContext(request)
        web_context.require_input(results=True)
        event = web_context.user_event
        tournament = web_context.tournament
        round_ = web_context.round
        extra_game = web_context.extra_game
        result = web_context.result
        if result not in EXTRA_GAME_RESULTS or not extra_game.has_both_players:
            raise ClientException(
                f'The extra game [{extra_game.key}] cannot take the result [{result}].'
            )
        if tournament.awaits_publication(round_):
            raise ClientException(
                f'Round [{round_}] of tournament [{tournament.id}] is not published.'
            )
        held = extra_game.stored_result
        shown_result = self._shown_value(request)
        if shown_result is not None and held not in (shown_result, result):
            Message.warning(
                request,
                (
                    _(
                        'The result of board {board} was cleared by someone else '
                        'in the meantime: nothing was recorded.'
                    )
                    if held == Result.NO_RESULT
                    else _(
                        'The result of board {board} was changed to {result} by '
                        'someone else in the meantime: nothing was recorded.'
                    )
                ).format(board=extra_game.label, result=str(held)),
            )
        elif shown_result is None or held == shown_result:
            tournament.set_extra_game_result(extra_game, result)
            PairingsAdminController.publish_new_user_results(
                channels,
                event.uniq_id,
                tournament.id,
                round_,
                extra_game.team_board.boards,
            )
        return self._user_screen_render(
            web_context,
            template_name='user/screen/content_update.html',
            trigger_event='close_modal',
        )
