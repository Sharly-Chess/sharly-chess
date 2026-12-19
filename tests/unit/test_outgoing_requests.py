"""Where the application sends the requests it makes for the users."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import patch

import pytest
import requests

from common.remote_file import get_remote_file
from plugins.chessevent.chessevent_session import (
    MAX_REDIRECTIONS,
    ChessEventSession,
    ChessEventTournamentRequestData,
)
from plugins.chessevent.exceptions import ChessEventStatusError

REQUEST_DATA = ChessEventTournamentRequestData('event', 'user', 'secret', 'tournament')


def response(status_code: int, location: str = '', content: bytes = b''):
    answer = requests.Response()
    answer.status_code = status_code
    answer.url = ChessEventSession.DOWNLOAD_URL
    answer._content = content
    if location:
        answer.headers['location'] = location
    return answer


@pytest.mark.unit
@pytest.mark.parametrize(
    'location', [f'{ChessEventSession.DOWNLOAD_URL}/', '/download/']
)
def test_chessevent_redirects_to_itself(location: str):
    with patch.object(
        ChessEventSession,
        'post',
        side_effect=[response(301, location), response(200, content=b'data')],
    ) as post:
        assert ChessEventSession().read_tournament_data(REQUEST_DATA) == 'data'
    assert post.call_args.args == (f'{ChessEventSession.DOWNLOAD_URL}/',)


@pytest.mark.unit
@pytest.mark.parametrize(
    'location',
    [
        'https://example.org/download/',
        ChessEventSession.DOWNLOAD_URL.replace('https:', 'http:'),
    ],
)
def test_the_chessevent_password_is_sent_nowhere_else(location: str):
    with (
        patch.object(
            ChessEventSession, 'post', return_value=response(301, location)
        ) as post,
        pytest.raises(ChessEventStatusError),
    ):
        ChessEventSession().read_tournament_data(REQUEST_DATA)
    post.assert_called_once()


@pytest.mark.unit
def test_the_chessevent_redirections_are_limited():
    with (
        patch.object(
            ChessEventSession, 'post', return_value=response(302, '/download/')
        ) as post,
        pytest.raises(ChessEventStatusError),
    ):
        ChessEventSession().read_tournament_data(REQUEST_DATA)
    assert post.call_count == MAX_REDIRECTIONS + 1


@pytest.fixture
def local_server():
    """A server of this computer, and the requests it got."""
    received: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    yield server.server_port, received
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.mark.unit
@pytest.mark.parametrize(
    'host', ['127.0.0.1', 'localhost', '127.1', '0.0.0.0', '[::ffff:127.0.0.1]']
)
def test_an_image_is_not_read_from_this_computer(local_server, host: str):
    port, received = local_server
    with pytest.raises(requests.RequestException):
        get_remote_file(f'http://{host}:{port}/image.png')
    assert not received


@pytest.mark.unit
def test_an_image_is_read_from_another_computer(local_server):
    port, received = local_server
    with patch('common.remote_file._leads_to_this_computer', return_value=False):
        answer = get_remote_file(f'http://127.0.0.1:{port}/image.png')
    assert answer.status_code == 200
    assert received == ['/image.png']
