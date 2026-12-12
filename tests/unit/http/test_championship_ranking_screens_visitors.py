"""The rankings of a championship, seen by the visitors of the venue."""

import pytest
from litestar.testing import TestClient

from tests.unit.http import test_championship_ranking_screens as screens
from tests.unit.http.client import ApiClient

championship = screens.championship


@pytest.mark.unit
def test_a_visitor_sees_the_ranking_on_a_public_screen(
    lan: TestClient, api: ApiClient, championship: screens.Championship
):
    screen = screens.create_screen(api)
    assert len(screens.rows(screens.view(lan, screen.uniq_id))) == len(screens.PLAYERS)
