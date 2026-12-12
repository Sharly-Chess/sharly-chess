"""The Sharly-Chess.com account this computer is signed in to.

Signing in belongs to the computer rather than to an event. An arbiter signs in
once on the laptop they work from, and every feature that acts for them on the
site uses that one sign-in.

The exchange is the authorization code flow with PKCE, the one the site offers
first-party applications: no secret has to be kept on a computer that anyone
can open.

The site rotates refresh tokens on every use and revokes the whole family when
a spent one comes back, so the tokens are held in one place and refreshed under
one lock: two refreshes racing each other would sign the computer out.
"""

import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from logging import Logger
from threading import RLock
from collections.abc import Callable
from typing import Any

import requests

from common.exception import SharlyChessException
from common.logger import get_logger
from database.sqlite.config.config_database import ConfigDatabase
from web.urls import build_get_url

logger: Logger = get_logger()

#: Where the site lives. Overridable so that a development build can be
#: pointed at a local one.
ACCOUNT_SITE_URL: str = os.getenv('SHARLY_CHESS_COM_URL') or 'https://sharly-chess.com'

#: The application is a public client: it holds no secret, and proves itself
#: with PKCE instead.
CLIENT_ID: str = 'sharlychess'

REQUEST_TIMEOUT: int = 20

#: Refreshed this far ahead of expiry, so that a token does not lapse between
#: being read and being used.
REFRESH_MARGIN = timedelta(minutes=2)

#: Every scope the features of the application need. The sign-in asks for all
#: of them at once, so that one sign-in serves every feature.
_scopes: list[str] = []

_refresh_lock = RLock()


def register_scope(scope: str) -> None:
    """Declares a scope a feature needs from the account."""
    if scope not in _scopes:
        _scopes.append(scope)


def scopes() -> tuple[str, ...]:
    return tuple(_scopes)


class AccountSiteUnreachableError(SharlyChessException):
    """The site could not be asked, which is not the same as a refusal."""


class AccountRefusedError(SharlyChessException):
    """The site answered, and said no."""

    def __init__(self, message: str, status_code: int, data: dict[str, Any]):
        super().__init__(message)
        self.status_code = status_code
        self.data = data


@dataclass(frozen=True)
class AccountTokens:
    access_token: str
    refresh_token: str
    expires_at: datetime

    @property
    def is_fresh(self) -> bool:
        return datetime.now() + REFRESH_MARGIN < self.expires_at


def authorisation_url(redirect_uri: str, state: str, code_challenge: str) -> str:
    """Where to send the arbiter's browser to sign in."""
    return build_get_url(
        ACCOUNT_SITE_URL,
        '/api/oauth/authorize',
        {
            'client_id': CLIENT_ID,
            'redirect_uri': redirect_uri,
            'scope': ' '.join(scopes()),
            'state': state,
            'code_challenge': code_challenge,
            'code_challenge_method': 'S256',
            'response_type': 'code',
        },
    )


def _tokens_from_response(data: dict[str, Any]) -> AccountTokens:
    return AccountTokens(
        access_token=data['access_token'],
        refresh_token=data['refresh_token'],
        expires_at=datetime.now() + timedelta(seconds=data['expires_in']),
    )


def _post_token_request(data: dict[str, str]) -> AccountTokens:
    try:
        response = requests.post(
            ACCOUNT_SITE_URL + '/api/oauth/token',
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            data={**data, 'client_id': CLIENT_ID},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as e:
        raise AccountSiteUnreachableError(
            f'Sharly-Chess.com could not be reached: {e}'
        ) from e
    if response.status_code >= 500:
        # The site is having a bad minute, not disowning the account.
        raise AccountSiteUnreachableError(
            f'Sharly-Chess.com answered {response.status_code}.'
        )
    if not response.ok:
        logger.debug(
            'Token request refused: %s %s', response.status_code, response.text
        )
        raise SharlyChessException('The account could not be signed in.')
    return _tokens_from_response(response.json())


#: Told when the account changes, so that whatever is showing it can say so.
_listeners: list[Callable[[], None]] = []


def on_account_change(listener: Callable[[], None]) -> None:
    _listeners.append(listener)


def _announce_change() -> None:
    for listener in _listeners:
        try:
            listener()
        except Exception as e:
            # Nothing that merely wanted to know may stop the account changing.
            logger.warning('A listener could not be told of the account: %s', e)


def store_tokens(tokens: AccountTokens | None) -> None:
    with ConfigDatabase(write=True) as database:
        database.update_account_tokens(
            tokens.access_token if tokens else None,
            tokens.refresh_token if tokens else None,
            tokens.expires_at.timestamp() if tokens else None,
        )
    _announce_change()


def stored_tokens() -> AccountTokens | None:
    with ConfigDatabase() as database:
        stored_config = database.load_stored_config()
    if (
        not stored_config.account_access_token
        or not stored_config.account_refresh_token
        or stored_config.account_token_expires_at is None
    ):
        return None
    return AccountTokens(
        access_token=stored_config.account_access_token,
        refresh_token=stored_config.account_refresh_token,
        expires_at=datetime.fromtimestamp(stored_config.account_token_expires_at),
    )


def complete_sign_in(code: str, code_verifier: str, redirect_uri: str) -> None:
    """Exchanges the code the browser came back with, and remembers the account."""
    tokens = _post_token_request(
        {
            'grant_type': 'authorization_code',
            'code': code,
            'code_verifier': code_verifier,
            'redirect_uri': redirect_uri,
        }
    )
    store_tokens(tokens)


def sign_out() -> None:
    store_tokens(None)


def access_token() -> str | None:
    """A token good to use now, refreshed if it is about to lapse.

    A refused refresh means the account has been signed out elsewhere, and is
    treated as signing out here. Being unable to ask is not a refusal: the
    token in hand is returned while it is still good, and the next attempt
    tries again, rather than sending the arbiter back to a browser over a venue
    network that dropped for a minute.
    """
    with _refresh_lock:
        tokens = stored_tokens()
        if tokens is None:
            return None
        if tokens.is_fresh:
            return tokens.access_token

        try:
            refreshed = _post_token_request(
                {'grant_type': 'refresh_token', 'refresh_token': tokens.refresh_token}
            )
        except AccountSiteUnreachableError as e:
            logger.info('The sign-in could not be renewed, keeping it: %s', e)
            if datetime.now() < tokens.expires_at:
                return tokens.access_token
            raise
        except SharlyChessException:
            logger.info('The Sharly-Chess.com sign-in has lapsed.')
            sign_out()
            return None

        store_tokens(refreshed)
        return refreshed.access_token


def is_signed_in() -> bool:
    return stored_tokens() is not None


def api_request(
    method: str, path: str, json: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Calls the site's API as the signed-in account.

    Raises `AccountSiteUnreachableError` when the site could not be asked, and
    `AccountRefusedError` when it answered with a refusal, including when
    nobody is signed in.
    """
    token = access_token()
    if token is None:
        raise AccountRefusedError('Not signed in to Sharly-Chess.com.', 401, {})
    try:
        response = requests.request(
            method,
            ACCOUNT_SITE_URL + '/api/v1' + path,
            headers={'Authorization': f'Bearer {token}'},
            json=json,
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as e:
        raise AccountSiteUnreachableError(
            f'Sharly-Chess.com could not be reached: {e}'
        ) from e
    if response.status_code >= 500:
        raise AccountSiteUnreachableError(
            f'Sharly-Chess.com answered {response.status_code}.'
        )
    try:
        payload = response.json()
    except ValueError:
        payload = None
    data: dict[str, Any] = payload if isinstance(payload, dict) else {}
    if not response.ok:
        if response.status_code == 401:
            # The token was refused although it looked good: the account was
            # signed out on the site.
            sign_out()
        raise AccountRefusedError(
            data.get('error_description') or f'Refused ({response.status_code}).',
            response.status_code,
            data,
        )
    return data
