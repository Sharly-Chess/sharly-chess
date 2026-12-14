"""Coming back from signing in to Sharly-Chess.com in the browser.

A feature sends the browser to the site with `start_sign_in`, and the browser
comes back here with a code, exchanged for an access token held in memory under
the name the feature gave (see `HeldSignIns`). The address it comes back to is
this server's own, reached the way the arbiter reached it, so a laptop on a
venue network needs nothing opened or forwarded.

The proof that the exchange belongs to this computer is kept in memory only: it
is worth nothing once used, and an installation restarted mid-sign-in should
start again rather than honour something it cannot vouch for.
"""

from dataclasses import dataclass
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
from web.controllers.base_controller import BaseController
from web.messages import Message
from web.sharly_chess_account import (
    HeldSignIns,
    authorisation_url,
    exchange_code,
)
from web.urls import build_internal_get_url, index_url
from web.utils import PKCEUtils

logger: Logger = get_logger()

#: Long enough for someone to sign in, short enough that an abandoned attempt
#: does not sit around waiting to be used.
EXCHANGE_EXPIRATION = timedelta(minutes=10)


@dataclass(frozen=True)
class _PendingExchange:
    code_verifier: str
    hold_name: str
    next_url: str | None
    expires_at: datetime


class _PendingExchanges:
    """The proofs of sign-ins under way, by their state."""

    def __init__(self) -> None:
        self._by_state: dict[str, _PendingExchange] = {}
        self._lock = Lock()

    def start(self, state: str, exchange: _PendingExchange) -> None:
        with self._lock:
            self._discard_expired()
            self._by_state[state] = exchange

    def take(self, state: str) -> _PendingExchange | None:
        """The exchange started with this state, taken only once."""
        with self._lock:
            self._discard_expired()
            return self._by_state.pop(state, None)

    def _discard_expired(self) -> None:
        now = datetime.now()
        for state, exchange in list(self._by_state.items()):
            if exchange.expires_at <= now:
                del self._by_state[state]


_pending = _PendingExchanges()


def _local_path(next_url: str | None) -> str | None:
    """The page to come back to, only if it is a page of this server."""
    if next_url and next_url.startswith('/') and not next_url.startswith('//'):
        return next_url
    return None


def _callback_url(request: HTMXRequest) -> str:
    return build_internal_get_url(request, 'account-callback')


def start_sign_in(
    request: HTMXRequest, hold_name: str, scope: str, next_url: str | None
) -> Redirect:
    """Sends the browser to sign in, for a token held under `hold_name`, and
    back to `next_url` afterwards."""
    state = PKCEUtils.generate_state()
    code_verifier = PKCEUtils.generate_code_verifier()
    _pending.start(
        state,
        _PendingExchange(
            code_verifier=code_verifier,
            hold_name=hold_name,
            next_url=_local_path(next_url),
            expires_at=datetime.now() + EXCHANGE_EXPIRATION,
        ),
    )
    logger.info('Sharly-Chess.com sign-in started')
    return Redirect(
        authorisation_url(
            redirect_uri=_callback_url(request),
            state=state,
            code_challenge=PKCEUtils.generate_code_challenge(code_verifier),
            scope=scope,
        )
    )


class SharlyChessAccountController(BaseController):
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
        elif (pending := _pending.take(oauth_state)) is None:
            Message.error(request, _('The sign-in took too long, please try again.'))
        else:
            next_url = pending.next_url
            try:
                access_token, expires_in = exchange_code(
                    code, pending.code_verifier, _callback_url(request)
                )
                HeldSignIns.hold(pending.hold_name, access_token, expires_in)
                logger.info('Signed in to Sharly-Chess.com')
            except SharlyChessException as e:
                logger.error('Sharly-Chess.com sign-in failed: %s', e)
                Message.error(
                    request,
                    _('The sign-in could not be completed, consult the logs.'),
                )
        return Redirect(next_url or index_url(request))
