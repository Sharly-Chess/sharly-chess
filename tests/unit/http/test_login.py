"""Signing in from a device of the network."""

from typing import Any

import pytest
from litestar.testing import TestClient
from litestar.types import Receive, Scope, Send

from data.access_levels.access_levels import ResultsEntryAccessLevel
from database.sqlite.event.event_database import EventDatabase
from tests.unit.http.access_level_fixtures import PASSWORD, PUBLIC_EVENT_ID
from tests.unit.http.conftest import LAN_IP
from tests.unit.http.test_access_levels import sign_in
import web.login_attempts
from web.login_attempts import MAX_ATTEMPTS, WAIT_SECONDS, login_attempts

SESSION_COOKIE = 'sharly-chess-session'


@pytest.fixture(autouse=True)
def no_previous_attempts():
    login_attempts.clear()
    yield
    login_attempts.clear()


OTHER_ACCOUNT = 'other'


def create_other_account(http: TestClient) -> None:
    created = http.post(
        f'/account-create/{PUBLIC_EVENT_ID}',
        data={
            'first_name': 'Test',
            'last_name': OTHER_ACCOUNT,
            'password': PASSWORD,
            'active': 'on',
        },
    )
    assert created.status_code == 200


def log_in(
    lan: TestClient,
    password: str,
    last_name: str = ResultsEntryAccessLevel.static_id(),
):
    with EventDatabase(PUBLIC_EVENT_ID) as database:
        account_id = next(
            account.id
            for account in database.load_stored_accounts()
            if account.last_name == last_name
        )
    return lan.post(
        f'/profile-login/{PUBLIC_EVENT_ID}',
        data={'account_id': str(account_id), 'password': password},
    )


def logged_in(response) -> bool:
    return 'HX-Redirect' in response.headers


@pytest.mark.unit
def test_logging_in_changes_the_session_id(http: TestClient, lan: TestClient, events):
    sign_in(http, lan, [ResultsEntryAccessLevel])
    lan.cookies.clear()
    lan.cookies.set(SESSION_COOKIE, 'chosen-by-someone-else')
    response = log_in(lan, PASSWORD)
    assert logged_in(response)
    new_id = response.cookies[SESSION_COOKIE]
    assert new_id != 'chosen-by-someone-else'

    lan.cookies.clear()
    lan.cookies.set(SESSION_COOKIE, 'chosen-by-someone-else')
    answer = lan.get(f'/profile-modal/{PUBLIC_EVENT_ID}')
    assert 'profile-logout' not in answer.text
    assert SESSION_COOKIE not in answer.cookies

    lan.cookies.clear()
    lan.cookies.set(SESSION_COOKIE, new_id)
    assert 'profile-logout' in lan.get(f'/profile-modal/{PUBLIC_EVENT_ID}').text


@pytest.mark.unit
def test_the_attempts_to_log_in_are_limited(http: TestClient, lan: TestClient, events):
    sign_in(http, lan, [ResultsEntryAccessLevel])
    lan.cookies.clear()
    for _attempt in range(MAX_ATTEMPTS):
        assert 'Invalid password.' in log_in(lan, 'wrong').text
    refused = log_in(lan, PASSWORD)
    assert not logged_in(refused)
    assert 'Too many attempts.' in refused.text


@pytest.mark.unit
def test_the_attempts_count_whatever_the_account(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [ResultsEntryAccessLevel])
    create_other_account(http)
    lan.cookies.clear()
    for _attempt in range(MAX_ATTEMPTS - 1):
        log_in(lan, 'wrong')
    log_in(lan, 'wrong', OTHER_ACCOUNT)
    for last_name in (ResultsEntryAccessLevel.static_id(), OTHER_ACCOUNT):
        refused = log_in(lan, PASSWORD, last_name)
        assert not logged_in(refused)
        assert 'Too many attempts.' in refused.text


class FromAnotherDevice:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] in ('http', 'websocket'):
            scope['client'] = (LAN_IP.rsplit('.', 1)[0] + '.26', 0)
        await self.app(scope, receive, send)


@pytest.mark.unit
def test_the_other_devices_can_still_log_in(
    app, http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [ResultsEntryAccessLevel])
    lan.cookies.clear()
    for _attempt in range(MAX_ATTEMPTS):
        log_in(lan, 'wrong')
    with TestClient(FromAnotherDevice(app)) as other_device:
        assert logged_in(log_in(other_device, PASSWORD))


@pytest.mark.unit
def test_the_device_can_log_in_again_after_a_minute(
    http: TestClient, lan: TestClient, events, monkeypatch
):
    sign_in(http, lan, [ResultsEntryAccessLevel])
    lan.cookies.clear()
    now = [1000.0]
    monkeypatch.setattr(web.login_attempts, 'monotonic', lambda: now[0])
    for _attempt in range(MAX_ATTEMPTS):
        log_in(lan, 'wrong')
    now[0] += WAIT_SECONDS - 1
    assert 'Too many attempts.' in log_in(lan, PASSWORD).text
    now[0] += 1
    assert logged_in(log_in(lan, PASSWORD))


@pytest.mark.unit
def test_a_successful_login_forgets_the_attempts(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [ResultsEntryAccessLevel])
    for _round in range(2):
        for _attempt in range(MAX_ATTEMPTS - 1):
            log_in(lan, 'wrong')
        assert logged_in(log_in(lan, PASSWORD))


@pytest.mark.unit
def test_a_successful_login_keeps_the_attempts_for_the_other_accounts(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [ResultsEntryAccessLevel])
    create_other_account(http)
    lan.cookies.clear()
    for _attempt in range(MAX_ATTEMPTS - 1):
        log_in(lan, 'wrong')
    assert logged_in(log_in(lan, PASSWORD, OTHER_ACCOUNT))
    lan.cookies.clear()
    assert 'Invalid password.' in log_in(lan, 'wrong').text
    assert 'Too many attempts.' in log_in(lan, PASSWORD).text
