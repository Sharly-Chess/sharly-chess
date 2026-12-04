import pytest

from common.local_host_name import host_name_candidates, normalize_host_name


@pytest.mark.parametrize(
    'text, expected',
    [
        ('sharly', 'sharly'),
        ('  Salle A  ', 'salle-a'),
        ('Échecs_Rennes', 'echecs-rennes'),
        ('open.local', 'open'),
        ('club-2', 'club-2'),
        ('a' * 61, 'a' * 61),
    ],
)
def test_normalize_host_name(text: str, expected: str) -> None:
    assert normalize_host_name(text) == expected


@pytest.mark.parametrize(
    'text', ['', '   ', '-open', 'open-', 'open.club', 'open!', 'a' * 62]
)
def test_normalize_host_name_rejects(text: str) -> None:
    assert normalize_host_name(text) is None


def test_host_name_candidates() -> None:
    candidates = host_name_candidates('open')
    assert candidates[:3] == ['open', 'open-2', 'open-3']
    assert candidates[-1] == 'open-9'
