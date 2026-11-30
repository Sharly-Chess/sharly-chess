"""The ranking of the players found by name in the local FFE and FIDE
databases."""

import sqlite3

import pytest

from database.sqlite.local_source_database import LocalSourcePlayerDatabase


def _ranked_names(search: str) -> list[str]:
    connection = sqlite3.connect(':memory:')
    connection.execute('CREATE TABLE player (last_name, first_name, federation)')
    connection.executemany(
        'INSERT INTO player VALUES (?, ?, ?)',
        [
            ('HERBAUT', 'Leon', 'FRA'),
            ('LE HAZIF', 'Herve', 'FRA'),
            ('LE HER', 'Clement', 'FRA'),
            ('DUHERT', 'Marc', 'FRA'),
            ('AUBRY', 'Pascal', 'FRA'),
            ('AUBERT', 'Jean-Pascal', 'FRA'),
            ("D'AUBIGNY", 'Pascal', 'FRA'),
        ],
    )
    rank, params = LocalSourcePlayerDatabase._name_rank(search.split(), 'FRA')
    rows = connection.execute(
        f'SELECT last_name, first_name FROM player ORDER BY {rank}, last_name, first_name',
        params,
    ).fetchall()
    connection.close()
    return [f'{last_name} {first_name}' for last_name, first_name in rows]


@pytest.mark.unit
def test_a_compound_last_name_ranks_as_a_last_name() -> None:
    assert _ranked_names('le her')[:3] == [
        'LE HER Clement',
        'HERBAUT Leon',
        'LE HAZIF Herve',
    ]


@pytest.mark.unit
def test_a_later_word_of_the_last_name_ranks_as_a_first_name() -> None:
    names = _ranked_names('her')
    assert names[:3] == ['HERBAUT Leon', 'LE HAZIF Herve', 'LE HER Clement']
    assert names.index('LE HER Clement') < names.index('DUHERT Marc')


@pytest.mark.unit
def test_a_first_name_and_a_last_name_keep_their_order() -> None:
    assert _ranked_names('pascal aub')[:3] == [
        'AUBRY Pascal',
        'AUBERT Jean-Pascal',
        "D'AUBIGNY Pascal",
    ]
