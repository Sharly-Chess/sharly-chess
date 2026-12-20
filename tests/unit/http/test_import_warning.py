"""What the import form says of the TRF file picked in it."""

from pathlib import Path

import pytest
from litestar.testing import TestClient

from tests.unit.http.access_level_fixtures import PUBLIC_EVENT_ID

TRF06_FILE = Path(__file__).parents[2] / 'trf' / 'example_trf06.trf'


@pytest.mark.unit
def test_what_a_trf06_file_lacks_is_shown_as_a_list(http: TestClient, events):
    response = http.post(
        f'/tournament-import/check-trf/{PUBLIC_EVENT_ID}',
        files={'file': (TRF06_FILE.name, TRF06_FILE.read_bytes(), 'text/plain')},
    )
    assert response.status_code < 300
    assert 'message-warning' in response.text
    assert '<ul class="mb-0"><li>' in response.text
    assert '&lt;' not in response.text
