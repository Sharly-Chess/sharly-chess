"""The requests the pages of other sites send through a browser."""

import pytest
from litestar.exceptions import WebSocketDisconnect
from litestar.testing import TestClient

from web.request_origin import is_local_host_name

# Any route reached by POST without preparation.
POST_URL = '/slow-request'
BODY = {
    'url': '/',
    'kind': 'test',
    'total': 1,
    'queued': 1,
    'before_request': 1,
    'connect': 1,
    'server': 1,
    'download': 1,
    'transfer_size': 1,
}


@pytest.mark.unit
@pytest.mark.parametrize(
    ('headers', 'status'),
    [
        ({}, 204),
        ({'Origin': 'http://testserver.local'}, 204),
        ({'Origin': 'http://192.168.1.2:8080', 'Host': '192.168.1.2:8080'}, 204),
        ({'Origin': 'null', 'Sec-Fetch-Site': 'same-origin'}, 204),
        ({'Origin': 'https://example.com'}, 403),
        ({'Origin': 'null'}, 403),
        ({'Origin': 'http://localhost:3000', 'Host': 'localhost:8080'}, 403),
        ({'Sec-Fetch-Site': 'cross-site'}, 403),
        ({'Sec-Fetch-Site': 'same-site'}, 403),
    ],
)
def test_only_the_pages_of_the_application_may_act(
    http: TestClient, headers: dict[str, str], status: int
):
    assert http.post(POST_URL, json=BODY, headers=headers).status_code == status


@pytest.mark.unit
def test_a_link_of_another_site_leads_to_the_application(http: TestClient):
    response = http.get('/', headers={'Sec-Fetch-Site': 'cross-site'})
    assert response.status_code == 200


@pytest.mark.unit
def test_a_public_name_does_not_lead_to_the_computer_itself(
    http: TestClient, lan: TestClient
):
    headers = {'Host': 'example.com:8080'}
    assert http.get('/', headers=headers).status_code == 403
    assert lan.get('/', headers=headers).status_code == 200


@pytest.mark.unit
def test_another_site_does_not_follow_the_live_updates(http: TestClient):
    with (
        pytest.raises(WebSocketDisconnect),
        http.websocket_connect('/ws', headers={'Origin': 'https://example.com'}),
    ):
        pass


@pytest.mark.unit
@pytest.mark.parametrize(
    ('host', 'local'),
    [
        ('127.0.0.1:8080', True),
        ('[::1]:8080', True),
        ('localhost', True),
        ('SHARLY.local:80', True),
        ('my-computer:8080', True),
        ('example.com', False),
        ('127.0.0.1.example.com', False),
        ('[', False),
    ],
)
def test_local_host_names(host: str, local: bool):
    assert is_local_host_name(host) is local
