"""The names given by the users stay text wherever they are shown."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from common.i18n.utils import parse_jinja_template
from data.print_documents.individual_teams import ClubIndividualTeamType
from data.print_documents.page_layout import css_string
from web.settings import template_engine

NAME = """</script><img src=x onerror='a("\\`")'>"""


@pytest.mark.unit
def test_a_message_is_shown_as_text():
    assert '<img' not in parse_jinja_template(
        '/common/alert.html', {'message': NAME, 'type': 'error'}
    )


@pytest.mark.unit
def test_a_style_sheet_holds_any_title():
    assert not set('<>&') & set(css_string(NAME))


@pytest.mark.unit
def test_the_name_of_a_team_is_text_and_its_label_is_marked():
    team_type = ClubIndividualTeamType()
    with patch.object(team_type, 'get_team_base_name', return_value=NAME):
        name = team_type.build_team_name(SimpleNamespace(), 'A')  # type: ignore[arg-type]
    assert '<img' not in name
    assert '<span class="team-label">A</span>' in name


@pytest.mark.unit
def test_a_copied_value_is_not_part_of_the_script():
    markup = template_engine.engine.from_string(
        "{% import '/common/macros.j2' as macros with context %}"
        '<i {{ macros.click_to_copy_attributes(value) }}></i>'
    ).render(value=NAME)
    assert '<img' not in markup
    assert 'onclick="navigator.clipboard.writeText(this.dataset.copiedValue)"' in markup
