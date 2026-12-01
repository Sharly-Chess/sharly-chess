"""The queries of the remote _FFE_ SQL Server cannot be run against an
in-memory database: these tests check what they are built from."""

import asyncio
import re
import sqlite3
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any

import pytest

from plugins.ffe.ffe_sql_server import FFESqlServer


class _QueryCapture(FFESqlServer):
    # The queries of all the connections, the searches opening a second one
    queries: list[tuple[str, list[Any]]]
    first_players: list[Any]
    cancellations: int

    def __init__(self) -> None:
        self.cancelled = False

    async def __aenter__(self) -> _QueryCapture:
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass

    def cancel(self) -> None:
        self.cancelled = True
        _QueryCapture.cancellations += 1

    async def _get_stored_players_by_condition(
        self,
        condition: str,
        params: list,
        order_by: str | None = None,
        offset: int | None = None,
        limit: int | None = None,
        recompile: bool = False,
    ) -> list:
        self.queries.append((f'{condition} ORDER BY {order_by}', params))
        return self.first_players if _ranked_below_the_words(condition) else []


def _ranked_below_the_words(condition: str) -> bool:
    return re.search(r'END\s*< \d+(?= ORDER BY|$)', condition) is not None


@pytest.fixture(autouse=True)
def _reset_capture() -> None:
    _QueryCapture.queries = []
    _QueryCapture.first_players = []
    _QueryCapture.cancellations = 0
    FFESqlServer._first_players_counts.clear()


def _run(coroutine: Coroutine[Any, Any, Any]) -> None:
    # The playwright fixtures of the suite already run a loop here
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(asyncio.run, coroutine).result()


@pytest.mark.parametrize(
    'search', ['DUPONT', 'LOUSTALOT-BARBE SERGENT', "O'NEILL KIAN", '1503014 X']
)
def test_search_binds_every_parameter(search: str) -> None:
    server = _QueryCapture()
    _run(server.search_player(search, 'FRA', 0, 20, {'gender_filter': 'F'}))
    assert len(server.queries) == 2
    for query, params in server.queries:
        # The driver formats the query with the % operator
        assert query % tuple(f'@P{i}' for i in range(len(params)))


@pytest.mark.parametrize(
    ('search', 'words_cut_at_length', 'abbreviated_words'),
    [
        ('LE', 0, 0),
        ('DUPONT', 0, 0),
        ('DUPONT JEAN', 0, 0),
        ('MERCIER PIQUEMAL', 0, 2),
        ('FOURNIERE DE SAINT', 0, 2),
        ('DE LA FOURNIERE DE SAINT', 5, 5),
        ('SERGENT LOUSTALOT BARBE', 3, 3),
    ],
)
def test_only_searches_longer_than_the_names_match_cut_names(
    search: str, words_cut_at_length: int, abbreviated_words: int
) -> None:
    server = _QueryCapture()
    _run(server.search_player(search, 'FRA', 0, 20))
    for query, _params in server.queries:
        for field in ('joueur.Nom', 'joueur.Prenom'):
            assert query.count(f'WHEN LEN({field}) = 20') == words_cut_at_length
            assert query.count(f"WHEN RIGHT({field}, 1) = '.'") == abbreviated_words


def test_the_players_whose_last_name_a_word_starts_fill_the_page_alone() -> None:
    _QueryCapture.first_players = ['DUPONT Jean'] * 20
    server = _QueryCapture()
    players: list[Any] = []

    async def search() -> None:
        players.extend(await server.search_player('DUPONT JEAN', 'FRA', 0, 20))
        await asyncio.gather(*FFESqlServer._background_scans)

    _run(search())
    assert players == _QueryCapture.first_players
    [first_players_query] = [
        query for query, _params in server.queries if _ranked_below_the_words(query)
    ]
    assert first_players_query.count('< 2 ORDER BY') == 1
    assert _QueryCapture.cancellations == 1


def test_the_scan_gives_the_page_the_first_players_do_not_fill() -> None:
    _QueryCapture.first_players = ['DUPONT Jean'] * 19
    server = _QueryCapture()
    players: list[Any] = []

    async def search() -> None:
        players.extend(await server.search_player('DUPONT JEAN', 'FRA', 0, 20))

    _run(search())
    assert players == []
    assert len(server.queries) == 2
    assert _QueryCapture.cancellations == 0


def test_the_pages_past_the_first_players_are_only_scanned() -> None:
    _QueryCapture.first_players = ['DUPONT Jean'] * 5
    server = _QueryCapture()
    _run(server.search_player('DUPONT JEAN', 'FRA', 0, 20))
    assert len(server.queries) == 2
    _QueryCapture.queries = []
    _run(server.search_player('DUPONT JEAN', 'FRA', 1, 20))
    [(query, _params)] = server.queries
    assert not _ranked_below_the_words(query)
    _QueryCapture.queries = []
    _run(server.search_player('DUPONT JEAN', 'FRA', 1, 20, {'gender_filter': 'F'}))
    assert len(server.queries) == 2


def test_names_are_read_without_doubled_apostrophes_and_trailing_spaces() -> None:
    assert FFESqlServer._read_name("O''NEILL") == "O'NEILL"
    assert FFESqlServer._read_name('DUPONT ') == 'DUPONT'


def test_names_with_an_apostrophe_are_looked_up_both_ways() -> None:
    assert FFESqlServer._held_names("O'NEILL") == ["O'NEILL", "O''NEILL"]
    assert FFESqlServer._held_names('DUPONT') == ['DUPONT']


def test_name_keys_bind_both_ways_of_holding_an_apostrophe() -> None:
    server = _QueryCapture()
    _run(
        server.get_stored_players_by_name_keys([("O'NEILL", 'KIAN', date(2001, 1, 1))])
    )
    # Nothing found, the abbreviated names are looked up next
    [(query, params), (abbreviation_query, abbreviation_params)] = server.queries
    assert sorted(params) == sorted(["O'NEILL", 'KIAN', "O''NEILL", 'KIAN'])
    assert query % tuple(f'@P{i}' for i in range(len(params)))
    assert abbreviation_params == ["O'NEILL", "O'N%"]
    assert abbreviation_query % tuple(f'@P{i}' for i in range(len(abbreviation_params)))


def _ranked_players(search: str) -> list[tuple[str, str, int]]:
    """The last name, first name and rank of a few players in the order of
    the search, the CASE blocks being plain enough SQL for SQLite to run."""
    connection = sqlite3.connect(':memory:')
    connection.execute('CREATE TABLE joueur (Ref, Nom, Prenom, Federation)')
    connection.executemany(
        'INSERT INTO joueur VALUES (?, ?, ?, ?)',
        [
            (1, 'HERBAUT', 'LEON', 'FRA'),
            (2, 'LE HAZIF', 'HERVE', 'FRA'),
            (3, 'LE HER', 'CLEMENT', 'FRA'),
            (4, 'DUHERT', 'MARC', 'FRA'),
            (5, 'AUBRY', 'PASCAL', 'FRA'),
            (6, 'AUBERT', 'JEAN-PASCAL', 'FRA'),
            (7, "D'AUBIGNY", 'PASCAL', 'FRA'),
        ],
    )
    name_search = _QueryCapture()._name_search(search, 'FRA', None)
    rows = connection.execute(
        f'SELECT Nom, Prenom, {name_search.rank} FROM joueur '
        f'ORDER BY {name_search.order_by}'.replace('%s', '?'),
        name_search.rank_params * 2,
    ).fetchall()
    connection.close()
    return rows


def _ranked_names(search: str) -> list[str]:
    return [
        f'{last_name} {first_name}'
        for last_name, first_name, _ in _ranked_players(search)
    ]


def test_a_compound_last_name_ranks_as_a_last_name() -> None:
    assert _ranked_names('LE HER')[:3] == [
        'LE HER CLEMENT',
        'HERBAUT LEON',
        'LE HAZIF HERVE',
    ]


def test_a_later_word_of_the_last_name_ranks_as_a_first_name() -> None:
    names = _ranked_names('HER')
    assert names[:3] == ['HERBAUT LEON', 'LE HAZIF HERVE', 'LE HER CLEMENT']
    assert names.index('LE HER CLEMENT') < names.index('DUHERT MARC')


def test_a_first_name_and_a_last_name_keep_their_order() -> None:
    assert _ranked_names('PASCAL AUB')[:3] == [
        'AUBRY PASCAL',
        'AUBERT JEAN-PASCAL',
        "D'AUBIGNY PASCAL",
    ]


@pytest.mark.parametrize('search', ['LE HER', 'HER', 'PASCAL AUB'])
def test_the_first_players_have_their_last_name_started_by_some_word(
    search: str,
) -> None:
    # They are looked for among the last names some word starts
    words = search.split()
    for last_name, _first_name, rank in _ranked_players(search):
        if rank < len(words):
            assert any(last_name.startswith(word) for word in words)


def test_a_club_alone_is_scanned_by_name() -> None:
    """Without words, the club lists its players in a single scan, in the
    order of their names."""
    server = _QueryCapture()
    _run(server.search_player('', 'FRA', 1, 20, {'club_filter': 'Echiquier'}))
    [(query, params)] = server.queries
    assert 'club.Nom LIKE' in query
    assert 'joueur.Nom IS NOT NULL' in query
    assert 'CASE' not in query
    assert query.endswith('ORDER BY joueur.Nom, joueur.Prenom, joueur.Ref')
    assert params[0] == '%Echiquier%'
    assert query % tuple(f'@P{i}' for i in range(len(params)))


def test_a_club_alone_has_no_first_players() -> None:
    server = _QueryCapture()
    result: list[Any] = []

    async def search() -> None:
        result.append(
            await server.search_first_players(
                '', 'FRA', 0, 20, {'club_filter': 'Echiquier'}
            )
        )

    _run(search())
    assert result == [None]
    assert not server.queries


def test_a_missing_name_is_read_as_empty() -> None:
    assert FFESqlServer._read_name(None) == ''


def test_players_are_read_by_ffe_id_in_pages_that_bind_every_parameter() -> None:
    server = _QueryCapture()
    ffe_ids = list(range(1, FFESqlServer.FFE_IDS_PAGE_SIZE + 2))
    _run(server.get_stored_players_by_ffe_ids(ffe_ids))
    assert [len(params) for __, params in server.queries] == [
        FFESqlServer.FFE_IDS_PAGE_SIZE,
        1,
    ]
    for query, params in server.queries:
        assert query % tuple(f'@P{i}' for i in range(len(params)))


def test_no_ffe_id_reads_nothing() -> None:
    server = _QueryCapture()
    _run(server.get_stored_players_by_ffe_ids([]))
    assert not server.queries
