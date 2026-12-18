import pytest
from litestar.testing import TestClient

HTMX = {'HX-Request': 'true'}


@pytest.mark.unit
@pytest.mark.parametrize(
    'path',
    [
        # A name leading out of the folder of the events
        '/event/..%5Cx/tournaments',
        '/event-export/..%5Cx',
        # An unknown event
        '/event/no-such-event/tournaments',
        # An address no route answers
        '/no/such/page',
    ],
)
def test_the_error_page_of_an_htmx_request_is_drawn(http: TestClient, path: str):
    """The error page of an event that does not exist looked the event up
    again, and the one of an address no route answers read a session not
    opened yet: both failed inside the error handler, writing two complete
    tracebacks to the log and answering with an internal server error."""
    response = http.get(path, headers=HTMX)
    assert response.status_code == 200
    assert '404' in response.text
