"""Reading and deleting a tournament through its Chess-Results.com settings
page, against pages saved from Chess-Results.com."""

import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import requests

from plugins.chess_results.chess_results_check import (
    DELETE_BUTTON,
    CRTournamentState,
    check,
    delete,
    read_state,
)

PAGES = Path(__file__).parent / 'chess_results_pages'

CREDENTIALS = {
    'CHESS_RESULTS_AES_KEY': '00' * 32,
    'CHESS_RESULTS_AES_IV': '00' * 16,
}


def _page(name: str) -> str:
    return (PAGES / f'{name}.html').read_text(encoding='utf-8')


class _Response:
    def __init__(self, text: str, status_code: int = 200):
        self.text = text
        self.status_code = status_code


@pytest.mark.parametrize(
    ('saved_page', 'state'),
    [
        ('deletable', CRTournamentState.DELETABLE),
        ('finished', CRTournamentState.FINISHED),
        ('deleted', CRTournamentState.DELETED),
        ('taken', CRTournamentState.TAKEN),
    ],
)
def test_the_settings_page_tells_the_state_of_the_tournament(
    saved_page: str, state: CRTournamentState
) -> None:
    assert read_state(_page(saved_page)) == state


def test_an_unexpected_page_tells_nothing() -> None:
    assert read_state('<html><body>Maintenance</body></html>') == (
        CRTournamentState.UNKNOWN
    )


def test_a_tournament_that_cannot_be_reached_is_unknown() -> None:
    def _fail(*args: Any, **kwargs: Any) -> None:
        raise requests.ConnectionError('offline')

    with (
        patch.dict(os.environ, CREDENTIALS),
        patch('requests.get', _fail),
    ):
        assert check('1566767', '46706') == CRTournamentState.UNKNOWN


class _Session:
    """Chess-Results.com: the settings page until the delete button is sent,
    Record not found afterwards."""

    def __init__(self, page: str):
        self.page = page
        self.posts: list[tuple[str, list[tuple[str, tuple[None, str]]]]] = []

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def get(self, url: str, **kwargs: Any) -> _Response:
        return _Response(self.page)

    def post(self, url: str, files: Any, **kwargs: Any) -> _Response:
        self.posts.append((url, files))
        if any(name == DELETE_BUTTON for name, _ in files):
            self.page = _page('deleted')
        return _Response(self.page)


def _delete(page: str) -> tuple[CRTournamentState, _Session]:
    session = _Session(_page(page))
    with (
        patch.dict(os.environ, CREDENTIALS),
        patch('requests.Session', lambda: session),
        patch('requests.get', lambda url, **kwargs: _Response(session.page)),
    ):
        return delete('1566767', '46706'), session


def test_a_tournament_is_deleted_with_the_button_of_its_settings_page() -> None:
    state, session = _delete('deletable')
    assert state == CRTournamentState.DELETED
    [(url, files)] = session.posts
    assert url.startswith('https://chess-results.com/Stammdaten.aspx?')
    fields = {name: value for name, (_, value) in files}
    assert fields[DELETE_BUTTON] == 'Delete tournament'
    assert '__VIEWSTATE' in fields
    assert fields['ctl00$P1$txt_TNr'] == '1566767'
    assert fields['ctl00$P1$cbox_ShowElo'] == 'on'
    assert 'ctl00$P1$cbox_ShowEloN' not in fields
    assert 'ctl00$P1$cb_speichern' not in fields


@pytest.mark.parametrize(
    ('saved_page', 'state'),
    [
        ('finished', CRTournamentState.FINISHED),
        ('deleted', CRTournamentState.DELETED),
        ('taken', CRTournamentState.TAKEN),
    ],
)
def test_a_tournament_that_cannot_be_deleted_is_left_alone(
    saved_page: str, state: CRTournamentState
) -> None:
    result, session = _delete(saved_page)
    assert result == state
    assert session.posts == []
