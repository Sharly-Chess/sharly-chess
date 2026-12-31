from unittest.mock import MagicMock

import pytest

from common.local_host_name import (
    _Responder,
    host_name_candidates,
    normalize_host_name,
)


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


def test_the_name_is_announced_once_it_is_claimed() -> None:
    zeroconf = MagicMock()
    responder = _Responder.__new__(_Responder)
    responder.ip = '192.168.0.10'
    responder.zeroconf = zeroconf
    responder.info = None
    responder.announce()
    zeroconf.send.assert_not_called()

    responder.info = MagicMock()
    responder.announce()
    zeroconf.generate_service_broadcast.assert_called_once_with(responder.info, None)
    zeroconf.send.assert_called_once_with(
        zeroconf.generate_service_broadcast.return_value
    )
