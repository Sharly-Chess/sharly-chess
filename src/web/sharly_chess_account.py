"""Signing in to Sharly-Chess.com from the browser, for one task.

Nothing of the sign-in is kept on the computer. A feature that needs the
account for a moment (connecting an event, for instance) sends the browser to
the site, and is handed the access token when it comes back. The token is held
in memory under the name the feature gave, until it lapses or the feature lets
it go, and is lost when the application stops: what the feature keeps for later
is its own business, and narrower than the account.

The exchange is the authorization code flow with PKCE, the one the site offers
first-party applications: no secret has to be kept on a computer that anyone
can open.
"""

import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from logging import Logger
from threading import Lock
from typing import Any

import requests

from common.exception import SharlyChessException
from common.logger import get_logger
from web.urls import build_get_url

logger: Logger = get_logger()

#: Where the site lives. Overridable so that a development build can be
#: pointed at a local one, by either of the variables a development build may
#: already set.
ACCOUNT_SITE_URL: str = (
    os.getenv('SHARLY_CHESS_COM_URL')
    or os.getenv('SCE_BASE_URL')
    or 'https://sharly-chess.com'
)

#: The application is a public client: it holds no secret, and proves itself
#: with PKCE instead.
CLIENT_ID: str = 'sharlychess'

REQUEST_TIMEOUT: int = 20

#: A token is let go this far ahead of expiry, so that it does not lapse
#: between being read and being used.
EXPIRY_MARGIN = timedelta(minutes=2)


class AccountSiteUnreachableError(SharlyChessException):
    """The site could not be asked, which is not the same as a refusal."""


class AccountRefusedError(SharlyChessException):
    """The site answered, and said no."""

    def __init__(self, message: str, status_code: int, data: dict[str, Any]):
        super().__init__(message)
        self.status_code = status_code
        self.data = data


def authorisation_url(
    redirect_uri: str, state: str, code_challenge: str, scope: str
) -> str:
    """Where to send the browser to sign in."""
    return build_get_url(
        ACCOUNT_SITE_URL,
        '/api/oauth/authorize',
        {
            'client_id': CLIENT_ID,
            'redirect_uri': redirect_uri,
            'scope': scope,
            'state': state,
            'code_challenge': code_challenge,
            'code_challenge_method': 'S256',
            'response_type': 'code',
        },
    )


@dataclass(frozen=True)
class _HeldToken:
    access_token: str
    expires_at: datetime


class HeldSignIns:
    """The access tokens handed back by the browser, by the name of the task
    they were asked for."""

    _by_name: dict[str, _HeldToken] = {}  # noqa: RUF012
    _lock = Lock()

    @classmethod
    def hold(cls, name: str, access_token: str, expires_in: int) -> None:
        with cls._lock:
            cls._by_name[name] = _HeldToken(
                access_token, datetime.now() + timedelta(seconds=expires_in)
            )

    @classmethod
    def token(cls, name: str) -> str | None:
        """The token held for this task, while it is still good."""
        with cls._lock:
            held = cls._by_name.get(name)
            if held and datetime.now() + EXPIRY_MARGIN < held.expires_at:
                return held.access_token
            cls._by_name.pop(name, None)
            return None

    @classmethod
    def release(cls, name: str) -> None:
        with cls._lock:
            cls._by_name.pop(name, None)


def exchange_code(code: str, code_verifier: str, redirect_uri: str) -> tuple[str, int]:
    """Exchanges the code the browser came back with for an access token and
    its lifetime in seconds. The refresh token is not kept."""
    try:
        response = requests.post(
            ACCOUNT_SITE_URL + '/api/oauth/token',
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            data={
                'grant_type': 'authorization_code',
                'code': code,
                'code_verifier': code_verifier,
                'redirect_uri': redirect_uri,
                'client_id': CLIENT_ID,
            },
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
    if not response.ok:
        logger.debug(
            'Token request refused: %s %s', response.status_code, response.text
        )
        raise SharlyChessException('The account could not be signed in.')
    data = response.json()
    return data['access_token'], int(data['expires_in'])


def site_request(
    method: str,
    path: str,
    bearer: str,
    json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Calls the site with a bearer token or key.

    Raises `AccountSiteUnreachableError` when the site could not be asked, and
    `AccountRefusedError` when it answered with a refusal.
    """
    try:
        response = requests.request(
            method,
            ACCOUNT_SITE_URL + path,
            headers={'Authorization': f'Bearer {bearer}'},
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
        raise AccountRefusedError(
            data.get('error_description') or f'Refused ({response.status_code}).',
            response.status_code,
            data,
        )
    return data
