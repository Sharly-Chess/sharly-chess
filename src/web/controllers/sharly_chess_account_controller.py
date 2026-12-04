"""Signing this computer in to its Sharly-Chess.com account.

The browser is sent to the site to sign in and comes back here with a code,
which is exchanged for the tokens kept on this computer. The address it comes
back to is this server's own, reached the way the arbiter reached it, so a
laptop on a venue network needs nothing opened or forwarded.

The proof that the exchange belongs to this computer is kept in memory only: it
is worth nothing once used, and an installation restarted mid-sign-in should
start again rather than honour something it cannot vouch for.
"""

from datetime import datetime, timedelta
from logging import Logger
from threading import Lock
from typing import Annotated

from litestar import get
from litestar.params import FromQuery, QueryParameter
from litestar.response import Redirect
from litestar_htmx import HTMXRequest

from common.exception import SharlyChessException
from common.i18n import _
from common.logger import get_logger
from data.access_levels.actions import AuthAction
from web.controllers.base_controller import BaseController
from web.guards import ActionGuard
from web.messages import Message
from web.sharly_chess_account import (
    authorisation_url,
    complete_sign_in,
    sign_out,
)
from web.urls import build_internal_get_url, index_url
from web.utils import PKCEUtils

logger: Logger = get_logger()

#: Long enough for someone to sign in, short enough that an abandoned attempt
#: does not sit around waiting to be used.
EXCHANGE_EXPIRATION = timedelta(minutes=10)


class _PendingExchanges:
    """The proofs of sign-ins under way, with the page each one returns to."""

    def __init__(self) -> None:
        self._by_state: dict[str, tuple[str, str | None, datetime]] = {}
        self._lock = Lock()

    def start(self, state: str, code_verifier: str, next_url: str | None) -> None:
        with self._lock:
            self._discard_expired()
            self._by_state[state] = (
                code_verifier,
                next_url,
                datetime.now() + EXCHANGE_EXPIRATION,
            )

    def take(self, state: str) -> tuple[str, str | None] | None:
        """The verifier and return page for this exchange, taken only once."""
        with self._lock:
            self._discard_expired()
            pending = self._by_state.pop(state, None)
        return (pending[0], pending[1]) if pending else None

    def _discard_expired(self) -> None:
        now = datetime.now()
        for state, (_verifier, _next, expires_at) in list(self._by_state.items()):
            if expires_at <= now:
                del self._by_state[state]


def _local_path(next_url: str | None) -> str | None:
    """The page to come back to, only if it is a page of this server."""
    if next_url and next_url.startswith('/') and not next_url.startswith('//'):
        return next_url
    return None


class SharlyChessAccountController(BaseController):
    _pending = _PendingExchanges()

    @staticmethod
    def _callback_url(request: HTMXRequest) -> str:
        return build_internal_get_url(request, 'account-callback')

    @get(
        path='/account/sign-in',
        name='account-sign-in',
        guard=[ActionGuard(AuthAction.MANAGE_APPLICATION_SETTINGS)],
    )
    async def account_sign_in(
        self,
        request: HTMXRequest,
        next_url: Annotated[str | None, QueryParameter(name='next')] = None,
    ) -> Redirect:
        state = PKCEUtils.generate_state()
        code_verifier = PKCEUtils.generate_code_verifier()
        self._pending.start(state, code_verifier, _local_path(next_url))
        logger.info('Sharly-Chess.com sign-in started')
        return Redirect(
            authorisation_url(
                redirect_uri=self._callback_url(request),
                state=state,
                code_challenge=PKCEUtils.generate_code_challenge(code_verifier),
            )
        )

    @get(path='/account/callback', name='account-callback')
    async def account_callback(
        self,
        request: HTMXRequest,
        code: FromQuery[str | None] = None,
        error: FromQuery[str | None] = None,
        # `state` is Litestar's own: a handler taking it would be given the
        # application state instead.
        oauth_state: Annotated[str | None, QueryParameter(name='state')] = None,
    ) -> Redirect:
        next_url: str | None = None
        if error:
            logger.info('Sharly-Chess.com sign-in refused: %s', error)
            Message.error(request, _('The sign-in was refused.'))
        elif not code or not oauth_state:
            Message.error(request, _('The sign-in did not complete.'))
        elif (pending := self._pending.take(oauth_state)) is None:
            Message.error(request, _('The sign-in took too long, please try again.'))
        else:
            code_verifier, next_url = pending
            try:
                complete_sign_in(code, code_verifier, self._callback_url(request))
                logger.info('Signed in to Sharly-Chess.com')
                Message.success(request, _('Signed in to Sharly-Chess.com.'))
            except SharlyChessException as e:
                logger.error('Sharly-Chess.com sign-in failed: %s', e)
                Message.error(
                    request,
                    _('The sign-in could not be completed, consult the logs.'),
                )
        return Redirect(next_url or index_url(request))

    @get(
        path='/account/sign-out',
        name='account-sign-out',
        guard=[ActionGuard(AuthAction.MANAGE_APPLICATION_SETTINGS)],
    )
    async def account_sign_out(
        self,
        request: HTMXRequest,
        next_url: Annotated[str | None, QueryParameter(name='next')] = None,
    ) -> Redirect:
        sign_out()
        logger.info('Signed out of Sharly-Chess.com')
        Message.success(request, _('Signed out of Sharly-Chess.com.'))
        return Redirect(_local_path(next_url) or index_url(request))
