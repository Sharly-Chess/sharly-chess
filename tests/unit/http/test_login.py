"""Signing in from a device of the network."""

import pytest
from litestar.testing import TestClient

from data.access_levels.access_levels import ResultsEntryAccessLevel
from database.sqlite.event.event_database import EventDatabase
from tests.unit.http.access_level_fixtures import PUBLIC_EVENT_ID
from tests.unit.http.test_access_levels import PASSWORD, sign_in
from web.login_attempts import MAX_ATTEMPTS, login_attempts

SESSION_COOKIE = 'sharly-chess-session'


@pytest.fixture(autouse=True)
def no_previous_attempts():
    login_attempts.clear()
    yield
    login_attempts.clear()


def log_in(lan: TestClient, password: str):
    with EventDatabase(PUBLIC_EVENT_ID) as database:
        account_id = next(
            account.id
            for account in database.load_stored_accounts()
            if account.last_name == ResultsEntryAccessLevel.static_id()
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
def test_a_successful_login_forgets_the_attempts(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [ResultsEntryAccessLevel])
    for _round in range(2):
        for _attempt in range(MAX_ATTEMPTS - 1):
            log_in(lan, 'wrong')
        assert logged_in(log_in(lan, PASSWORD))
