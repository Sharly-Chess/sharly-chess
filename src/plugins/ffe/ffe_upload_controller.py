import asyncio
from functools import partial, cached_property
from pathlib import Path
from typing import Any, Annotated

from litestar import get, post, patch
from litestar.enums import RequestEncodingType
from litestar.exceptions import NotFoundException
from litestar.params import Body, FromPath
from litestar.response import Template
from litestar_htmx import HTMXRequest, HTMXTemplate

from common.exception import SharlyChessException
from common.i18n import _, get_locale, ngettext, set_locale
from common.logger import get_logger
from data.access_levels.actions import AuthAction
from data.tournament import Tournament
from plugins.ffe import PLUGIN_NAME
from plugins.ffe.ffe_background_uploader import FfeBackgroundUploader
from plugins.ffe.ffe_session import FFESession
from plugins.ffe.ffe_team_session import FFETeamSession, GroupOverwrite
from plugins.ffe.utils import FFEUtils, FFE_UPLOAD_DELAY
from plugins.utils import PluginUtils
from web.controllers.admin.base_admin_controller import AdminWebContext
from web.controllers.admin.base_event_admin_controller import (
    BaseEventAdminController,
)
from web.controllers.base_controller import WebContext
from web.guards import EventGuard, TournamentActionGuard
from web.messages import Message
from web.uploads import discard_upload

get_data = partial(PluginUtils.get_plugin_data, PLUGIN_NAME)
logger = get_logger()


class FfeWebContext(AdminWebContext):
    def __init__(
        self,
        request: HTMXRequest,
        tournament_id: int | None = None,
        reload_event: bool = False,
    ):
        super().__init__(request, reload_event=reload_event)
        event = self.get_admin_event()
        self.tournament: Tournament | None = None
        if tournament_id:
            try:
                self.tournament = event.tournaments_by_id[tournament_id]
            except KeyError:
                raise NotFoundException(
                    f'Tournament [{tournament_id}] not found.'
                ) from None

    def get_tournament(self) -> Tournament:
        assert self.tournament is not None
        return self.tournament

    @cached_property
    def allowed_tournaments(self) -> list[Tournament]:
        return self.client.allowed_tournaments_for_action(AuthAction.PUBLISH_RESULTS)

    @property
    def ffe_configured_tournaments(self) -> list[Tournament]:
        return [
            tournament
            for tournament in self.allowed_tournaments
            if FFEUtils.is_configured(tournament)
        ]

    @property
    def auto_upload_tournaments(self) -> list[Tournament]:
        return [
            tournament
            for tournament in self.allowed_tournaments
            if FFEUtils.supports_auto_upload(tournament)
        ]

    @property
    def ffe_rules_tournaments(self) -> list[Tournament]:
        """The tournaments rules can be uploaded for: the team module
        has no rules upload."""
        return [
            tournament
            for tournament in self.ffe_configured_tournaments
            if not FFEUtils.supports_team_transfer(tournament)
        ]

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'ffe_utils': FFEUtils,
            'tournament': self.tournament,
            'allowed_tournaments': self.allowed_tournaments,
            'ffe_configured_tournaments': self.ffe_configured_tournaments,
            'ffe_rules_tournaments': self.ffe_rules_tournaments,
            'auto_upload_tournaments': self.auto_upload_tournaments,
            'FFE_UPLOAD_DELAY': FFE_UPLOAD_DELAY,
        }


class FfeUploadController(BaseEventAdminController):
    """Controller for all the endpoints sent from the FFE upload modal."""

    # Litestar declares `guards` on `Controller` as an instance variable, so
    # it cannot be narrowed to a class variable here.
    guards = [EventGuard(), TournamentActionGuard(AuthAction.PUBLISH_RESULTS)]  # noqa: RUF012

    @classmethod
    def _render_ffe_upload_modal(
        cls,
        web_context: FfeWebContext,
        message: str | None = None,
        message_type: str | None = None,
    ) -> HTMXTemplate:
        template_context = web_context.template_context
        template_context |= {
            'message': message,
            'message_type': message_type,
        }
        return cls._render_modal('/ffe_upload_modal.html', template_context)

    @get(
        path='/ffe/upload-modal/{event_uniq_id:str}',
        name='ffe-upload-modal',
    )
    async def htmx_ffe_upload_modal(
        self,
        request: HTMXRequest,
    ) -> Template:
        return self._render_ffe_upload_modal(FfeWebContext(request))

    @classmethod
    def _render_ffe_rules_upload_modal(
        cls,
        web_context: FfeWebContext,
        data: dict[str, str] | None = None,
        errors: dict[str, str] | None = None,
    ) -> HTMXTemplate:
        if data is None:
            data = WebContext.values_dict_to_form_data(
                {'all_tournaments': True}
                | {
                    f'tournament_{tournament.id}': True
                    for tournament in web_context.ffe_rules_tournaments
                }
            )
        template_context = web_context.template_context
        template_context |= {
            'data': data,
            'errors': errors or {},
        }
        return cls._render_modal('/ffe_rules_upload_modal.html', template_context)

    @get(
        path='/ffe/rules-upload-modal/{event_uniq_id:str}',
        name='ffe-rules-upload-modal',
    )
    async def htmx_ffe_rules_upload_modal(
        self,
        request: HTMXRequest,
    ) -> Template:
        return self._render_ffe_rules_upload_modal(FfeWebContext(request))

    @classmethod
    def _render_upload_results(cls, web_context: FfeWebContext) -> HTMXTemplate:
        return HTMXTemplate(
            template_name='/ffe_upload_results.html',
            context=web_context.template_context,
            re_swap='outerHTML',
            re_target='#upload-results',
        )

    @get(
        path='/ffe/upload-results/{event_uniq_id:str}',
        name='ffe-upload-results',
    )
    async def htmx_admin_ffe_upload_results(self, request: HTMXRequest) -> Template:
        return self._render_upload_results(FfeWebContext(request))

    @post(
        path='/ffe/ffe-upload/{event_uniq_id:str}',
        name='ffe-upload',
    )
    async def htmx_admin_ffe_upload(self, request: HTMXRequest) -> Template:
        web_context = FfeWebContext(request)
        FfeBackgroundUploader.upload_event_tournaments(web_context.allowed_tournaments)
        return self._render_upload_results(web_context)

    @post(
        path='/ffe/upload-modal/upload-tournament/{event_uniq_id:str}/{tournament_id:int}',
        name='ffe-modal-upload-tournament',
    )
    async def htmx_ffe_modal_upload_tournament(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
    ) -> Template:
        web_context = FfeWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        if overwrite := await self.preview_team_upload(tournament):
            return self.render_overwrite_modal(
                web_context.template_context, tournament, overwrite, from_card=False
            )

        FfeBackgroundUploader.schedule_upload(tournament, True)

        return self._render_upload_results(web_context)

    @staticmethod
    async def preview_team_upload(tournament: Tournament) -> GroupOverwrite | None:
        """What uploading a team competition would destroy on the site and
        needs confirming, if anything."""
        if not FFEUtils.supports_team_transfer(
            tournament
        ) or FFEUtils.ffe_actions_unavailable_message(tournament):
            return None
        return await asyncio.to_thread(FFETeamSession(tournament).preview_upload)

    @staticmethod
    def overwrite_confirmation_key(name: str) -> str:
        """The group name the arbiter types, as it is compared."""
        return ' '.join(name.split()).casefold()

    @classmethod
    def render_overwrite_modal(
        cls,
        template_context: dict[str, Any],
        tournament: Tournament,
        overwrite: GroupOverwrite,
        from_card: bool,
        error: str | None = None,
    ) -> HTMXTemplate:
        """The modal asking the arbiter to confirm an upload that would
        destroy the data of the group on the site. *from_card*: asked
        from the tournament card rather than the upload modal."""
        plugin_data = FFEUtils.get_tournament_plugin_data(tournament)
        return cls._render_modal(
            '/ffe_team_overwrite_modal.html',
            template_context
            | {
                'tournament': tournament,
                'overwrite': overwrite,
                'ffe_plugin_data': plugin_data,
                'from_card': from_card,
                'data': {},
                'errors': {'group_name': error} if error else {},
            },
        )

    @post(
        path='/ffe/upload-modal/confirm-overwrite/{event_uniq_id:str}/{tournament_id:int}',
        name='ffe-confirm-team-overwrite',
    )
    async def htmx_ffe_confirm_team_overwrite(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        """Upload a team competition whose upload rewrites a group the
        arbiter has confirmed by typing its name."""
        web_context = FfeWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        from_card = WebContext.form_data_to_bool(data, 'from_card')
        typed = WebContext.form_data_to_str(data, 'group_name') or ''
        group_name = FFEUtils.get_tournament_plugin_data(tournament).team_group_name
        confirmed = bool(group_name) and self.overwrite_confirmation_key(
            typed
        ) == self.overwrite_confirmation_key(group_name or '')
        if not confirmed:
            overwrite = await self.preview_team_upload(tournament)
            if overwrite is not None:
                return self.render_overwrite_modal(
                    web_context.template_context,
                    tournament,
                    overwrite,
                    from_card,
                    _('The name typed is not the name of the group.'),
                )
        if not from_card:
            FfeBackgroundUploader.schedule_upload(
                tournament, True, confirm_overwrite=confirmed
            )
            return self._render_ffe_upload_modal(FfeWebContext(request))
        await asyncio.to_thread(
            FfeBackgroundUploader.upload_tournament,
            tournament.event.uniq_id,
            tournament.id,
            confirm_overwrite=confirmed,
        )
        tournament = FfeWebContext(
            request, tournament_id, reload_event=True
        ).get_tournament()
        if FFEUtils.get_tournament_plugin_data(tournament).upload_failure_id:
            Message.error(
                request,
                _(
                    'Tournament upload failed, consult Menu > '
                    'Data Transfer > FFE for more details.'
                ),
            )
        else:
            Message.success(request, _('Tournament successfully uploaded.'))
        return self._render_empty_modal_and_messages(request)

    @post(
        path=(
            '/ffe/upload-modal/upload-period/{event_uniq_id:str}/'
            '{tournament_id:int}/{period_id:int}'
        ),
        name='ffe-modal-upload-period',
    )
    async def htmx_ffe_modal_upload_period(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        period_id: FromPath[int],
    ) -> Template:
        """Send one period, under the registration it was declared with
        — what a correction to a period already submitted needs."""
        web_context = FfeWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        period = next(
            (
                candidate
                for candidate in tournament.periods
                if candidate.id == period_id
            ),
            None,
        )
        if period is None:
            raise NotFoundException(f'Period [{period_id}] not found.')
        FfeBackgroundUploader.upload_period(tournament, period_id)
        return self._render_upload_results(web_context)

    @post(
        path=(
            '/ffe/upload-modal/make-period-visible/{event_uniq_id:str}/'
            '{tournament_id:int}/{period_id:int}'
        ),
        name='ffe-modal-make-period-visible',
    )
    async def htmx_ffe_modal_make_period_visible(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        period_id: FromPath[int],
    ) -> Template:
        """Show one period's registration on the FFE site, so that the
        players can see the games it carries and the arbiter that they
        reached the registration they were meant for."""
        web_context = FfeWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        period = next(
            (
                candidate
                for candidate in tournament.periods
                if candidate.id == period_id
            ),
            None,
        )
        if period is None:
            raise NotFoundException(f'Period [{period_id}] not found.')
        FfeBackgroundUploader.upload_tournament(
            tournament.event.uniq_id,
            tournament.id,
            set_visible=True,
            period_id=period_id,
        )
        message_type: str | None = None
        if FFEUtils.get_period_own_plugin_data(period).upload_failure_id:
            message = _('Period visibility could not be set.')
            message_type = 'error'
        else:
            message = _('Period is now visible on the FFE website.')
        return self._render_ffe_upload_modal(web_context, message, message_type)

    @post(
        path='/ffe/upload-modal/make-visible/{event_uniq_id:str}/{tournament_id:int}',
        name='ffe-modal-make-visible',
    )
    async def htmx_ffe_modal_make_visible(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
    ) -> Template:
        web_context = FfeWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        FfeBackgroundUploader.upload_tournament(
            tournament.event.uniq_id, tournament.id, set_visible=True
        )
        message_type: str | None = None
        if FFEUtils.get_tournament_plugin_data(tournament).upload_failure_id:
            message = _('Tournament visibility could not be set.')
            message_type = 'error'
        else:
            message = _('Tournament is now visible on the FFE website.')

        return self._render_ffe_upload_modal(web_context, message, message_type)

    @staticmethod
    def _upload_rules(
        tournaments: list[Tournament], rules_file: Path, locale: str
    ) -> list[str]:
        """Upload *rules_file* to each of *tournaments*, returning the names of
        those it failed for. Runs in a worker thread, hence the locale which is
        thread-local."""
        set_locale(locale)
        error_tournament_names: list[str] = []
        for tournament in tournaments:
            try:
                FFESession(tournament).upload_rules(rules_file)
            except SharlyChessException as error:
                logger.exception(
                    '%sError when uploading rules to the FFE website: %s',
                    tournament.log_prefix,
                    error,
                )
                error_tournament_names.append(tournament.name)
        return error_tournament_names

    @post(
        path='/ffe/upload-modal/upload-rules/{event_uniq_id:str}',
        name='ffe-modal-upload-rules',
    )
    async def htmx_ffe_modal_upload_rules(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, Any], Body(media_type=RequestEncodingType.MULTI_PART)
        ],
    ) -> Template:
        web_context = FfeWebContext(request)
        normalized_data = await WebContext.normalize_multipart_data(data)
        rules_file = WebContext.form_data_to_path(normalized_data, 'rules_file')
        if not rules_file or rules_file.suffix != '.pdf':
            if rules_file:
                message = _(
                    'Invalid file extension [{extension}] (expected: {expected}).'
                ).format(
                    extension=rules_file.suffix,
                    expected='.pdf',
                )
                discard_upload(rules_file)
            else:
                message = _('Please select a file.')
            return self._render_ffe_rules_upload_modal(
                web_context, normalized_data, {'rules_file': message}
            )

        selected_tournaments = [
            tournament
            for tournament in web_context.ffe_rules_tournaments
            if WebContext.form_data_to_bool(
                normalized_data, f'tournament_{tournament.id}'
            )
        ]
        error_tournament_names = await asyncio.to_thread(
            self._upload_rules, selected_tournaments, rules_file, get_locale()
        )
        message_type: str | None = None
        if len(error_tournament_names) == 0:
            message = _('Rules successfully uploaded.')
        else:
            message = ngettext(
                'Rules upload failed for tournament [{tournaments}].',
                'Rules upload failed for tournaments [{tournaments}].',
                len(error_tournament_names),
            ).format(tournaments=', '.join(error_tournament_names))
            message += ' ' + _('Consult the logs for more details.')
            message_type = 'error'
        discard_upload(rules_file)
        return self._render_ffe_upload_modal(web_context, message, message_type)

    @staticmethod
    def _set_tournament_auto_upload(tournament: Tournament, auto_upload: bool) -> None:
        if not FFEUtils.supports_auto_upload(tournament):
            return
        plugin_data = FFEUtils.get_tournament_plugin_data(tournament)
        plugin_data.auto_upload = auto_upload
        FFEUtils.update_tournament_plugin_data(tournament, plugin_data)
        if not auto_upload:
            FfeBackgroundUploader.remove_scheduled_upload(tournament)
        elif FfeBackgroundUploader.ffe_upload_needed(tournament):
            FfeBackgroundUploader.schedule_upload(tournament)

    @patch(
        path='/ffe/update-event-auto-upload/{event_uniq_id:str}',
        name='ffe-update-event-auto-upload',
    )
    async def htmx_ffe_update_event_auto_upload(
        self,
        request: HTMXRequest,
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> Template:
        web_context = FfeWebContext(request)
        auto_upload = WebContext.form_data_to_bool(data, 'auto_upload')
        for tournament in web_context.allowed_tournaments:
            self._set_tournament_auto_upload(tournament, auto_upload)
        return self._render_upload_results(FfeWebContext(request, reload_event=True))

    @patch(
        path='/ffe/update-tournament-auto-upload/{event_uniq_id:str}/{tournament_id:int}',
        name='ffe-update-tournament-auto-upload',
    )
    async def htmx_ffe_update_tournament_auto_upload(
        self,
        request: HTMXRequest,
        tournament_id: FromPath[int],
        data: Annotated[
            dict[str, str],
            Body(media_type=RequestEncodingType.URL_ENCODED),
        ],
    ) -> HTMXTemplate:
        web_context = FfeWebContext(request, tournament_id)
        tournament = web_context.get_tournament()
        self._set_tournament_auto_upload(
            tournament,
            WebContext.form_data_to_bool(
                data, f'tournament_auto_upload_{tournament.id}'
            ),
        )
        return self._render_upload_results(FfeWebContext(request, reload_event=True))
